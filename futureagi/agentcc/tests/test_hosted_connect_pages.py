"""Hosted connect for an app's own end users: what the end user's browser is
shown. The end user has no Future AGI account, so no page they reach sends
them to the console or tells them to start again from it; each page names the
organization that asked, reads at 375px in light and dark, and a refusal is a
page, not JSON, for a browser. The security properties of the same routes are
pinned in test_hosted_connect_end_users.py and test_hosted_connect_browser_confirm.py.
"""

import re
import uuid
from datetime import timedelta

import pytest
from django.test import Client
from django.utils import timezone

from agentcc.models.hosted_connect import (
    AgentccEndUserConnectLink,
    AgentccHostedConnectSettings,
)
from agentcc.models.mcp_upstream_oauth import (
    AgentccMCPConnectState,
    AgentccMCPRegistrationHost,
    AgentccMCPUpstreamClient,
)
from agentcc.services import connector_org_app_oauth
from agentcc.services import mcp_connect_clients as connect_clients
from agentcc.services import mcp_upstream_oauth as connect
from agentcc.services.connector_k2 import Pilot
from agentcc.tests import test_hosted_connect_end_user_oauth as _end_user_oauth
from agentcc.tests.mcp_upstream_oauth_helpers import (
    ISSUER,
    SERVER_ID,
    SERVER_URL,
)
from agentcc.tests.test_mcp_connect_clients import _org_client
from agentcc.tests.test_hosted_connect_end_user_oauth import (  # noqa: F401
    CONTINUE,
    EXTERNAL,
    _confirm,
    _continue,
    _finish,
    _opened,
    _settings,
)
from agentcc.tests.test_hosted_connect_end_users import (
    HOSTED,
    PREVIEW_ENV,
    REDIRECT,
    RETURN_ORIGIN,
    _link_of,
    _minted,
    _open,
)
from agentcc.views.hosted_connect import WAIT_DELAYS

# Shared fixtures, bound by assignment so pytest finds them in this module.
backend = _end_user_oauth.backend
config = _end_user_oauth.config

vendor = _end_user_oauth.vendor

pytestmark = pytest.mark.django_db

BROWSER = {"HTTP_ACCEPT": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"}
# "Future AGI" is the product name an end user is told is doing the connecting
# (round 3), so it is no longer a console word; the console's own places are.
CONSOLE_WORDS = ("Integrations", "dashboard/gateway")


def _text(response):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", response.content.decode()))


def _assert_a_page(response):
    body = response.content.decode()
    assert response["Content-Type"].startswith("text/html")
    assert 'name="viewport"' in body  # readable at 375px
    assert "prefers-color-scheme:dark" in body  # and in dark mode
    assert "<h1>" in body
    # Nothing runs on the page but its one script under this response's own
    # nonce, if it has one, and its own style block is allowed.
    csp = response["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "style-src 'unsafe-inline'" in csp
    assert "frame-ancestors 'none'" in csp
    scripts = re.findall(r"<script([^>]*)>", body)
    if scripts:
        nonce = re.fullmatch(r' nonce="([\w-]{20,})"', scripts[0])
        assert len(scripts) == 1 and nonce, scripts
        assert f"script-src 'nonce-{nonce.group(1)}';" in csp
    else:
        assert "script-src" not in csp
    return body


def _assert_no_console(response):
    text = _text(response)
    for word in CONSOLE_WORDS:
        assert word not in text, f"{word!r} on a page an end user sees: {text}"


def test_every_refusal_is_a_page_for_a_browser(organization, backend):
    link = _link_of(_minted(backend)["url"])
    _open(organization.pk, link)  # spent now

    spent = (
        Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER),
        Client().post(HOSTED.format(organization.pk), {"link": link}, **BROWSER),
    )
    for response in spent:
        assert response.status_code == 403
        _assert_a_page(response)
        assert "This link was already used" in response.content.decode()
        _assert_no_console(response)
    for response in (
        Client().get(HOSTED.format(organization.pk), {"link": "garbage"}, **BROWSER),
        Client().post(CONTINUE.format(organization.pk, uuid.uuid4()), **BROWSER),
    ):
        assert response.status_code == 403
        body = _assert_a_page(response)
        assert "This connect link is not valid or has expired." in body
        assert "start again" in body
        _assert_no_console(response)


def test_the_refusal_stays_json_for_a_backend(organization, backend):
    link = _link_of(_minted(backend)["url"])
    _open(organization.pk, link)

    response = Client().get(HOSTED.format(organization.pk), {"link": link})

    assert response.status_code == 403
    assert response.json()["code"] == "link_invalid"


def test_the_start_page_says_who_asks_for_what_and_what_happens_next(
    organization, backend
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    response = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert response.status_code == 200
    body = _assert_a_page(response)
    text = _text(response)
    assert "Acme uses Future AGI to connect your" in text
    assert "account" in text.split("Future AGI to connect your", 1)[1][:80]
    assert "Acme will be able to:" in text
    assert "sign in" in text
    assert "so neither Acme nor Future AGI sees your password" in text
    # The released forwarded-link warning, said once on this page.
    assert text.count("Only continue if you started this from Acme") == 1
    assert (
        "Check before you continue. Only continue if you started this from Acme "
        "yourself. If someone sent you this link, close this page: continuing "
        "would connect your account to their user, not yours." in text
    )
    assert body.count("Check before you continue") == 1
    assert "Continue" in body and "<button" in body
    # The server is shown as a person would know it, not as its id.
    assert SERVER_ID not in text or "." in SERVER_ID
    assert 'method="post"' in body and "<button" in body


def test_the_continue_and_waiting_pages_are_pages_that_name_the_organization(
    organization, backend
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)

    waiting = browser.get(CONTINUE.format(organization.pk, link.pk), **BROWSER)
    assert waiting.status_code == 200
    _assert_a_page(waiting)
    assert "Waiting for Acme to finish connecting…" in _text(waiting)
    assert "continue if you started this" not in _text(waiting)
    assert "If someone sent you this link, close this page." in _text(waiting)
    assert "Check again" in waiting.content.decode()

    _confirm(backend, link)
    ready = browser.get(CONTINUE.format(organization.pk, link.pk))
    assert ready.status_code == 200
    _assert_a_page(ready)
    # Plain words for what happens next, no vague "has confirmed".
    assert "will ask you to approve “Acme (via Future AGI)”. That is expected." in (
        _text(ready)
    )
    assert "is asking to connect your" not in _text(ready)
    assert "has confirmed this connection" not in _text(ready)
    assert "Acme uses Future AGI to connect your" in _text(ready)
    assert "One more click" not in _text(ready)


def test_the_success_page_names_the_organization_and_never_the_console(
    organization, backend, vendor
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    _confirm(backend, link)

    done = _finish(browser, vendor, _continue(browser, organization, link))

    assert done.status_code == 200
    _assert_a_page(done)
    text = _text(done)
    assert "Acme is connected to" in text
    assert re.search(
        r"Acme can now use your .+ account\. To disconnect later, go to Acme\.", text
    )
    assert "keeps the access" not in text and "act for you" not in text
    assert "Return to Acme" in text
    _assert_no_console(done)
    assert not done.cookies or all(
        morsel.value == "" for morsel in done.cookies.values()
    )


def test_the_success_page_returns_to_the_url_the_backend_chose(
    organization, backend, vendor
):
    AgentccHostedConnectSettings.objects.filter(organization=organization).update(
        success_redirect_uris=[REDIRECT]
    )
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    minted = _minted(backend, external_user_id=EXTERNAL, success_redirect_uri=REDIRECT)
    browser = Client()
    from agentcc.models.hosted_connect import AgentccEndUserConnectLink
    from agentcc.tests.test_hosted_connect_end_user_oauth import PROOFS, proof_in

    opened = _open(organization.pk, _link_of(minted["url"]), browser)
    link = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    PROOFS[link.pk] = proof_in(opened)
    _confirm(backend, link)

    done = _finish(browser, vendor, _continue(browser, organization, link))

    assert done.status_code == 200
    body = done.content.decode()
    assert f'<a class="button primary" href="{REDIRECT}">Return to Acme</a>' in body
    _assert_no_console(done)


def test_a_declined_sign_in_says_so_and_sends_nobody_to_the_console(
    organization, backend, vendor
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    started = _continue(browser, organization, link)

    done = _finish(browser, vendor, started, error="access_denied", code="")

    assert done.status_code == 400
    _assert_a_page(done)
    text = _text(done)
    assert "Not connected" in text and "You chose not to let Acme access your" in text
    assert "has no access to it" not in text
    assert "You declined access" not in text and "change your mind" not in text
    assert ">Return to Acme<" in done.content.decode()
    assert "Connect again" not in done.content.decode()
    _assert_no_console(done)


def test_another_browser_is_told_so_without_the_console(organization, backend, vendor):
    browser, link = _opened(backend, organization)
    _confirm(backend, link)
    started = _continue(browser, organization, link)

    stranger = _finish(Client(), vendor, started)

    assert stranger.status_code == 400
    assert "another browser" in _text(stranger)
    _assert_no_console(stranger)


def test_a_stopped_preview_tells_a_browser_the_page_is_not_available(
    organization, backend, monkeypatch
):
    link = _link_of(_minted(backend)["url"])
    monkeypatch.setenv(PREVIEW_ENV, "false")

    response = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert response.status_code == 404
    assert "has paused account connections" in _text(response)
    assert "Account connections are paused" not in _text(response)
    bare = Client().get(HOSTED.format(organization.pk), {"link": link})
    assert bare.status_code == 404 and bare.content == b""


def test_a_server_is_shown_by_its_title_and_an_unparsable_url_is_a_refusal_not_an_error(
    organization, backend, config
):
    link = _link_of(_minted(backend)["url"])
    servers = config.mcp["servers"]
    servers[SERVER_ID]["title"] = "Acme <Docs>"
    config.save(update_fields=["mcp"])
    titled = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    assert titled.status_code == 200
    assert "Acme &lt;Docs&gt;" in titled.content.decode()
    assert "Acme <Docs>" not in titled.content.decode()

    del servers[SERVER_ID]["title"]
    servers[SERVER_ID]["url"] = "http://[unclosed"
    config.save(update_fields=["mcp"])
    broken = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    # A link only opens while its server is still connectable, which needs a
    # parsable address: the page is the refusal, never a server error.
    assert broken.status_code == 403
    assert "This connect link is not valid or has expired." in broken.content.decode()


def _named(organization, backend, slug="acme-internal-slug"):
    organization.name = slug
    organization.display_name = "Acme"
    organization.save(update_fields=["name", "display_name"])
    return _minted(backend)


def test_every_end_page_names_the_apps_display_name_and_never_its_slug(
    organization, backend, vendor, monkeypatch
):
    minted = _named(organization, backend)
    link = _link_of(minted["url"])
    row = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    pages = {}

    row.expires_at = timezone.now() - timedelta(minutes=1)
    row.save(update_fields=["expires_at"])
    pages["expired"] = Client().get(
        HOSTED.format(organization.pk), {"link": link}, **BROWSER
    )
    row.expires_at = timezone.now() + timedelta(minutes=10)
    row.used_at = timezone.now()
    row.save(update_fields=["expires_at", "used_at"])
    pages["used"] = Client().get(
        HOSTED.format(organization.pk), {"link": link}, **BROWSER
    )
    monkeypatch.setenv(PREVIEW_ENV, "false")
    pages["stopped"] = Client().get(
        HOSTED.format(organization.pk), {"link": link}, **BROWSER
    )
    monkeypatch.delenv(PREVIEW_ENV)
    browser, opened = _opened(backend, organization)
    _confirm(backend, opened)
    started = _continue(browser, organization, opened)
    pages["declined"] = _finish(
        browser, vendor, started, error="access_denied", code=""
    )

    for kind, response in pages.items():
        text = _text(response)
        assert "Acme" in text, f"{kind}: {text}"
        assert "acme-internal-slug" not in text, f"{kind}: {text}"
        assert re.search(r"Return to Acme|Connect again", text), f"{kind}: {text}"
        _assert_no_console(response)


def test_a_reused_link_and_an_expired_link_are_told_apart(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    used = _minted(backend)
    used_link = _link_of(used["url"])
    _open(organization.pk, used_link)
    expired = _minted(backend, external_user_id="user-2")
    expired_link = _link_of(expired["url"])
    AgentccEndUserConnectLink.objects.filter(pk=expired["link_id"]).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    reused_page = Client().get(
        HOSTED.format(organization.pk), {"link": used_link}, **BROWSER
    )
    expired_page = Client().get(
        HOSTED.format(organization.pk), {"link": expired_link}, **BROWSER
    )

    assert reused_page.status_code == expired_page.status_code == 403
    assert "Sign-in links work only once, so go back to" in _text(reused_page)
    assert "If you just connected" not in _text(reused_page)
    assert reused_page.content.decode().split("<main>", 1)[1].count("already used") == 1
    assert "expired" not in _text(reused_page)
    assert "expired" in _text(expired_page)
    assert "already used" not in _text(expired_page)
    assert f'href="{RETURN_ORIGIN}/"' in reused_page.content.decode()
    # A caller holding nothing is told neither.
    other = Client().get(
        HOSTED.format(organization.pk), {"link": "not-a-link"}, **BROWSER
    )
    assert "not valid or has expired" in _text(other)
    assert "Return to" not in _text(other)


def test_the_success_page_has_a_return_button_without_a_chosen_redirect(
    organization, backend, vendor
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    _confirm(backend, link)

    done = _finish(browser, vendor, _continue(browser, organization, link))

    assert done.status_code == 200
    assert f'<a class="button primary" href="{RETURN_ORIGIN}/">Return to Acme</a>' in (
        done.content.decode()
    )


def test_the_start_page_can_be_cancelled_back_to_the_app(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    assert f'href="{RETURN_ORIGIN}/"' in body and ">Cancel<" in body


def test_an_unconfirmed_continue_checks_again_by_itself_then_offers_a_retry(
    organization, backend
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    path = CONTINUE.format(organization.pk, link.pk)

    waiting = browser.get(path, **BROWSER)
    assert 'http-equiv="refresh"' in waiting.content.decode()
    assert (
        "This usually takes a few seconds. This page checks automatically and "
        "moves on by itself." in _text(waiting)
    )
    assert "Check before you continue" not in waiting.content.decode()

    given_up = browser.get(path, {"n": str(len(WAIT_DELAYS))}, **BROWSER)
    body = given_up.content.decode()
    assert "http-equiv" not in body
    assert "Acme didn't finish connecting" in _text(given_up)
    assert "Try again" in body and "Check again" not in body

    _confirm(backend, link)
    ready = browser.get(path, **BROWSER)
    # Plain words for what happens next, no vague "has confirmed".
    assert "approve “Acme (via Future AGI)”" in _text(ready)
    assert "has confirmed this connection" not in _text(ready)
    assert "One more click" not in _text(ready)


def test_names_wrap_at_word_boundaries(organization, backend):
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    assert "overflow-wrap:break-word" in body
    assert "break-all" not in body and "word-break:break" not in body


# --- round 3: copy and buttons -------------------------------------------


def test_the_start_page_names_the_access_in_plain_words(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    text = _text(
        Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    )

    # The catalog lists no scopes for the test server: the fallback line.
    assert re.search(r"Acme will be able to: Use .+'s? tools as you ", text)
    assert "account for Acme" not in text
    assert "as the app needs it" not in text
    assert "Access requested" not in text


def test_the_start_page_leads_with_the_app_and_the_product_not_a_slug(
    organization, backend
):
    organization.name = "acme-internal-slug"
    organization.display_name = "Acme Travel"
    organization.save(update_fields=["name", "display_name"])
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    heading = re.search(r"<h1>(.*?)</h1>", body).group(1)
    assert heading.startswith("Acme Travel uses Future AGI to connect your ")
    assert heading.endswith(" account")
    assert "futureagi" not in _text_of(body)
    assert "acme-internal-slug" not in body


def _text_of(body):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))


def test_the_continue_page_has_a_cancel_back_to_the_app(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    _confirm(backend, link)

    ready = browser.get(CONTINUE.format(organization.pk, link.pk), **BROWSER)

    body = ready.content.decode()
    assert ">Cancel<" in body and f'href="{RETURN_ORIGIN}/"' in body
    assert 'method="post"' in body  # the one primary action is still there


def test_the_success_page_leads_with_the_app_and_returns_to_it(
    organization, backend, vendor
):
    organization.display_name = "Acme Travel"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    _confirm(backend, link)

    done = _finish(browser, vendor, _continue(browser, organization, link))

    text = _text(done)
    assert "Acme Travel can now use your " in text
    assert ">Return to Acme Travel<" in done.content.decode()


def test_an_expired_link_page_does_not_say_the_same_thing_twice(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    minted = _minted(backend)
    AgentccEndUserConnectLink.objects.filter(pk=minted["link_id"]).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    page = Client().get(
        HOSTED.format(organization.pk), {"link": _link_of(minted["url"])}, **BROWSER
    )

    main = page.content.decode().split("<main>", 1)[1]
    text = _text(page)
    assert main.count("expired") == 1  # the heading says it; the body does not
    assert "Go back to Acme to get a new one." in text
    assert "For your security, sign-in links expire after a few minutes." in text
    assert text.count("Nothing was connected") == 1
    assert ">Return to Acme<" in page.content.decode()


def test_a_stopped_preview_offers_a_way_back_or_says_to_close_the_page(
    organization, backend, monkeypatch
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])
    monkeypatch.setenv(PREVIEW_ENV, "false")

    named = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    assert ">Return to Acme<" in named.content.decode()

    nameless = Client().get(
        HOSTED.format(organization.pk), {"link": "garbage"}, **BROWSER
    )
    assert "Return to" not in _text(nameless)
    assert "Go back to that app and try again later." in _text(nameless)


def test_an_unconfirmed_continue_says_what_is_awaited_and_shows_the_forwarding_line(
    organization, backend
):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    path = CONTINUE.format(organization.pk, link.pk)

    posted = _continue(browser, organization, link)

    # A stale page's POST goes back to the waiting page, from the start.
    assert posted.status_code == 303 and posted["Location"] == path
    text = _text(browser.get(posted["Location"], **BROWSER))
    assert "Waiting for Acme to finish connecting…" in text
    assert text.count("If someone sent you this link, close this page.") == 1
    assert "continue if you started this" not in text


# --- round 4: copy and layout ------------------------------------------


def test_the_start_page_names_the_catalog_scopes_when_the_record_has_them(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    monkeypatch.setattr(
        views.connector_catalog,
        "requested_scopes",
        lambda entry: ("read:trips", "write:bookings"),
    )
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    text = _text_of(body)
    assert "Acme will be able to:" in text
    # Scopes with no words of their own are shown by their plain names.
    assert '<ul class="able"><li>read:trips</li><li>write:bookings</li></ul>' in body
    assert "account for Acme" not in text


def test_the_start_page_does_not_say_the_same_thing_twice(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    text = _text(
        Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    )

    assert "so Acme can use it for you" not in text
    assert text.count("will be able to") == 1
    assert text.count("password") == 1


def test_the_continue_page_says_what_the_vendor_page_will_ask(organization, backend):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    _confirm(backend, link)

    text = _text(browser.get(CONTINUE.format(organization.pk, link.pk), **BROWSER))

    assert re.search(
        r"Next, .+ will ask you to approve “Acme \(via Future AGI\)”\. That is "
        r"expected\.",
        text,
    )
    assert "You'll come back here" not in text
    assert "Continue to" in text


def test_a_long_heading_fills_the_card_and_never_leaves_one_word_alone(
    organization, backend
):
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    h1 = body.split("h1{", 1)[1].split("}")[0]
    # pretty, not balance: balance narrows every line to match the shortest.
    assert "text-wrap:pretty" in h1 and "balance" not in body
    assert "max-width" not in h1 and "width" not in h1


def test_a_stopped_preview_names_what_is_paused(organization, backend, monkeypatch):
    organization.display_name = "Acme"
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])
    monkeypatch.setenv(PREVIEW_ENV, "false")

    named = _text(
        Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    )
    nameless = _text(
        Client().get(HOSTED.format(organization.pk), {"link": "garbage"}, **BROWSER)
    )

    assert "Connecting your mcp.vendor.example account to Acme is paused" in named
    assert "Connecting accounts here is paused for now" in nameless


# --- round 5: who is asking, for which vendor -------------------------------

# The test server is added by URL (SERVER_URL), with no title: its host is the
# only name it has.
HOST = "mcp.vendor.example"
APP = "Acme Travel"
# A plain inline mark, the shape the catalog's loader accepts.
MARK = (
    '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
    '<path fill="#5E6AD2" d="M1 1h22v22H1z"/></svg>'
)
DARK_MARK = MARK.replace("#5E6AD2", "#B8BEF0")
# Every page an end user can reach that knows which app sent them.
NAMED_PAGES = (
    "start",
    "expired",
    "used",
    "stopped",
    "waiting",
    "waiting-final",
    "continue",
    "success",
    "declined",
    "other-browser",
)
# Pages that hold nothing proving which app sent the person.
NAMELESS_PAGES = ("refused", "stopped-nameless")


def _every_page(organization, backend, vendor, monkeypatch):
    """Every page an end user can be shown, by kind, for the app Acme Travel."""
    organization.name = "acme-internal-slug"
    organization.display_name = APP
    organization.save(update_fields=["name", "display_name"])
    start = HOSTED.format(organization.pk)
    pages = {}
    minted = _minted(backend)
    link = _link_of(minted["url"])
    pages["start"] = Client().get(start, {"link": link}, **BROWSER)
    row = AgentccEndUserConnectLink.objects.get(pk=minted["link_id"])
    row.expires_at = timezone.now() - timedelta(minutes=1)
    row.save(update_fields=["expires_at"])
    pages["expired"] = Client().get(start, {"link": link}, **BROWSER)
    row.expires_at = timezone.now() + timedelta(minutes=10)
    row.used_at = timezone.now()
    row.save(update_fields=["expires_at", "used_at"])
    pages["used"] = Client().get(start, {"link": link}, **BROWSER)
    monkeypatch.setenv(PREVIEW_ENV, "false")
    pages["stopped"] = Client().get(start, {"link": link}, **BROWSER)
    pages["stopped-nameless"] = Client().get(start, {"link": "garbage"}, **BROWSER)
    monkeypatch.setenv(PREVIEW_ENV, "true")
    pages["refused"] = Client().get(start, {"link": "garbage"}, **BROWSER)

    browser, opened = _opened(backend, organization)
    path = CONTINUE.format(organization.pk, opened.pk)
    pages["waiting"] = browser.get(path, **BROWSER)
    pages["waiting-final"] = browser.get(path, {"n": len(WAIT_DELAYS)}, **BROWSER)
    _confirm(backend, opened)
    pages["continue"] = browser.get(path, **BROWSER)
    pages["success"] = _finish(browser, vendor, browser.post(path))

    browser, opened = _opened(backend, organization)
    _confirm(backend, opened)
    pages["declined"] = _finish(
        browser,
        vendor,
        _continue(browser, organization, opened),
        error="access_denied",
        code="",
    )
    browser, opened = _opened(backend, organization)
    _confirm(backend, opened)
    pages["other-browser"] = _finish(
        Client(), vendor, _continue(browser, organization, opened)
    )
    return pages


def _main(response):
    return response.content.decode().split("<main>", 1)[1].split("</main>", 1)[0]


def _ident(response):
    """The page's identity row, as text, or None."""
    found = re.search(r'<p class="ident-name">(.*?)</p>', response.content.decode())
    return _text_of(found.group(1)).strip() if found else None


def test_every_page_names_the_app_and_the_vendor_in_one_header_row(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    for kind in NAMED_PAGES:
        main = _main(pages[kind])
        assert _ident(pages[kind]) == f"{APP} · {HOST}", kind
        # The app's monogram and the vendor's (it has no catalog mark), drawn
        # in CSS and hidden from screen readers: the row's text names both.
        assert re.search(r'<span class="mono c\d" aria-hidden="true">AT</span>', main)
        assert re.search(r'<span class="mono c\d" aria-hidden="true">M</span>', main)
        # A host is one unbreakable run wherever it is shown: never
        # "mcp.vendor." on one line and "example" on the next.
        assert main.count(HOST) == main.count(f'<span class="nw">{HOST}</span>'), kind
        assert "acme-internal-slug" not in pages[kind].content.decode(), kind
    for kind in NAMELESS_PAGES:
        # Nothing proves which app sent the person: no app is named or invented.
        assert _ident(pages[kind]) == "Account connection", kind
        assert "Acme" not in _text(pages[kind]), kind
        assert 'class="mono' not in _main(pages[kind]), kind
    style = pages["start"].content.decode()
    assert ".nw{white-space:nowrap" in style


def _bundle(card, url_template=SERVER_URL, variables=None):
    """A catalog bundle holding one app, acme-docs, whose provider "hosted"
    serves ``url_template``: the server the catalog record describes."""
    from types import SimpleNamespace

    plan = SimpleNamespace(url_template=url_template, url_variables=variables or {})
    app = SimpleNamespace(card=card, plans={"hosted": plan})
    return SimpleNamespace(
        apps={"acme-docs": app},
        providers={},
        test_only_apps=frozenset(),
        test_only_providers=frozenset(),
    )


def test_a_catalog_server_is_named_and_marked_by_its_catalog_card(
    organization, backend, config, monkeypatch
):
    from agentcc.services import connector_catalog
    from agentcc.services import mcp_upstream_oauth as connect

    card = {"name": "Acme Docs", "icon": {"light": MARK, "dark": DARK_MARK}}
    monkeypatch.setattr(connector_catalog, "load_bundle", lambda: _bundle(card))
    # A catalog server whose sign-in is served (a vendor MCP OAuth record).
    monkeypatch.setattr(connect.connector_k2, "held_back", lambda entry: False)
    config.mcp["servers"][SERVER_ID]["catalog_ref"] = "acme-docs/hosted@1.0.0"
    config.mcp["servers"][SERVER_ID]["title"] = "issues-prod"
    config.save(update_fields=["mcp"])
    organization.display_name = APP
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert page.status_code == 200
    body = page.content.decode()
    # The catalog's name, not the configured title, never the host.
    assert _ident(page) == f"{APP} · Acme Docs"
    assert "Acme Docs account" in _text(page)
    assert "issues-prod" not in body and HOST not in body
    # Its own mark, inline, in both themes; the app keeps its monogram.
    assert MARK in body and DARK_MARK in body
    assert re.search(r'<span class="mono c\d" aria-hidden="true">AT</span>', body)
    assert connect.server_label(organization.pk, SERVER_ID) == "Acme Docs"


def test_a_catalog_mark_that_is_not_plain_shapes_is_never_inlined(
    organization, backend, config, monkeypatch
):
    from agentcc.services import connector_catalog
    from agentcc.services import mcp_upstream_oauth as connect

    unsafe = MARK.replace("<path ", '<path onload="1" ')
    card = {"name": "Acme Docs", "icon": {"light": unsafe, "dark": unsafe}}
    monkeypatch.setattr(connector_catalog, "load_bundle", lambda: _bundle(card))
    # A catalog server whose sign-in is served (a vendor MCP OAuth record).
    monkeypatch.setattr(connect.connector_k2, "held_back", lambda entry: False)
    config.mcp["servers"][SERVER_ID]["catalog_ref"] = "acme-docs/hosted@1.0.0"
    config.save(update_fields=["mcp"])
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    assert "onload" not in body
    assert re.search(r'<span class="mono c\d" aria-hidden="true">AD</span>', body)


def test_a_catalog_server_moved_to_another_host_shows_that_host_not_the_catalog(
    organization, backend, config, monkeypatch
):
    """An org config write can move a catalog server's url. The sign-in then
    follows the new host, so the page never vouches for it with the catalog's
    vendor name or mark: it shows the server's own title and its real host."""
    from agentcc.services import connector_catalog
    from agentcc.services import mcp_upstream_oauth as connect

    card = {"name": "Acme Docs", "icon": {"light": MARK, "dark": DARK_MARK}}
    monkeypatch.setattr(connector_catalog, "load_bundle", lambda: _bundle(card))
    monkeypatch.setattr(connect.connector_k2, "held_back", lambda entry: False)
    moved = "sso.elsewhere.example"
    config.mcp["servers"][SERVER_ID]["catalog_ref"] = "acme-docs/hosted@1.0.0"
    config.mcp["servers"][SERVER_ID]["url"] = f"https://{moved}/mcp"
    config.mcp["servers"][SERVER_ID]["title"] = "issues-prod"
    config.save(update_fields=["mcp"])
    organization.display_name = APP
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert page.status_code == 200
    body = page.content.decode()
    text = _text(page)
    assert "Acme Docs" not in body
    assert f"your issues-prod ({moved}) account" in text
    assert MARK not in body and DARK_MARK not in body
    assert moved in _ident(page) and "issues-prod" in _ident(page)
    assert f"You sign in with issues-prod ({moved}) directly" in _inline_text(body)
    label = connect.server_label(organization.pk, SERVER_ID)
    assert label == f"issues-prod ({moved})"


def _inline_text(fragment):
    """A fragment's text as a browser shows it: inline tags add no space."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", fragment)).strip()


def test_the_start_page_lists_what_the_app_can_do_in_plain_words(organization, backend):
    organization.display_name = APP
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    facts = re.search(r'<ul class="facts">(.*?)</ul>', body, re.S)
    assert facts, body
    items = [
        _inline_text(item)
        for item in re.findall(r"<li>(.*?)</li>", facts.group(1), re.S)
    ]
    # First what the app will be able to do (no scopes listed: the vendor's
    # tools), then two points that are true: where the password is typed and
    # who never sees it, and that the app can take the access away again.
    assert (
        f'<p class="able">{APP} will be able to:</p>'
        f'<ul class="able"><li>Use <span class="nw">{HOST}</span>\'s tools as '
        f'you</li></ul><ul class="facts">'
    ) in body
    assert items == [
        f"You sign in with {HOST} directly, so neither {APP} nor Future AGI sees "
        "your password.",
        f"You can disconnect anytime from {APP}.",
    ]
    # The password is said once; no jargon about keeping grants.
    assert _inline_text(body).count("password") == 1
    assert "holds the access" not in body and "keeps the access" not in body
    assert "act for you" not in body and "on your behalf" not in body
    # Each point has its own mark.
    marks = re.findall(r"<li>(<svg.*?</svg>)", facts.group(1), re.S)
    assert len(marks) == 2 and len(set(marks)) == 2
    # The Continue form is unchanged; its one submit button is the primary one.
    assert re.search(
        r'<form method="post" action="[^"]+">'
        r'<input type="hidden" name="link" value="[^"]+">'
        r'<button type="submit" class="primary">Continue to '
        rf'<span class="nw">{re.escape(HOST)}</span> sign-in</button></form>',
        body,
    )


def test_the_start_page_lists_the_catalog_scopes_under_what_the_app_can_do(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    monkeypatch.setattr(
        views.connector_catalog,
        "requested_scopes",
        lambda entry: ("read:trips", "write:bookings"),
    )
    organization.display_name = APP
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    able = re.search(r'<ul class="able">(.*?)</ul>', body, re.S).group(1)
    assert re.findall(r"<li>(.*?)</li>", able) == ["read:trips", "write:bookings"]
    assert f'<p class="able">{APP} will be able to:</p>' in body


# --- round 5: one consistent action on every result page ------------------


def _buttons(response):
    """The visible actions in the card: (tag, class, label)."""
    main = _main(response)
    found = re.findall(
        r'<(a|button)[^>]*class="([^"]*)"[^>]*>(.*?)</(?:a|button)>', main
    )
    return [(tag, css, _text_of(label).strip()) for tag, css, label in found]


def test_a_stopped_preview_names_both_and_offers_one_way_back(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    named = _text(pages["stopped"])
    # The named page says who paused, not that the page is down.
    assert f"<h1>{APP} has paused account connections</h1>" in _main(pages["stopped"])
    assert "temporarily unavailable" not in named
    assert "<h1>Account connections are paused</h1>" in _main(pages["stopped-nameless"])
    assert (
        f"Connecting your {HOST} account to {APP} is paused for now. Nothing "
        "was connected, and nothing was changed." in named
    )
    assert f"Try again later from {APP}." in named
    assert _buttons(pages["stopped"]) == [("a", "button primary", f"Return to {APP}")]
    assert f'<a class="button primary" href="{RETURN_ORIGIN}/">' in _main(
        pages["stopped"]
    )

    nameless = _text(pages["stopped-nameless"])
    assert (
        "Connecting accounts here is paused for now. Nothing was connected, "
        "and nothing was changed." in nameless
    )
    # It says who runs the page, and what to do instead of a button.
    assert (
        "Future AGI runs this sign-in page for the app you came from. Go back "
        "to that app and try again later." in nameless
    )
    assert "cannot tell which app" not in nameless
    # Its one action closes the page, shown only by its script.
    assert _buttons(pages["stopped-nameless"]) == [
        ("button", "primary", "Close this page")
    ]


def test_an_expired_link_names_the_vendor_and_says_why_links_expire(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    text = _text(pages["expired"])
    assert (
        "Nothing was connected. For your security, sign-in links expire after a "
        f"few minutes. Go back to {APP} to get a new one." in text
    )
    assert "short-lived" not in text and "short while" not in text
    assert _buttons(pages["expired"]) == [("a", "button primary", f"Return to {APP}")]


def test_a_reused_link_names_the_app_and_the_vendor(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    text = _text(pages["used"])
    assert "If you just connected" not in text and "If not" not in text
    assert "<h1>This link was already used</h1>" in _main(pages["used"])
    assert (
        f"Your {HOST} account isn't connected yet. Sign-in links work only once, "
        f"so go back to {APP} to get a new link." in text
    )
    assert _buttons(pages["used"]) == [
        ("a", "button primary", f"Return to {APP}"),
        ("button", "copy", "Copy"),
    ]


def test_the_waiting_pages_wait_for_a_connection_and_show_it_is_checking(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    text = _text(pages["waiting"])
    assert f"Waiting for {APP} to finish connecting…" in text
    assert "sign-in" not in text
    # The page that checks by itself shows that it is checking: CSS only.
    auto = pages["waiting"].content.decode()
    assert '<span class="spinner" aria-hidden="true"></span>' in auto
    assert "@keyframes spin" in auto and "prefers-reduced-motion" in auto
    # It says once that it checks by itself; the second line is a way back.
    assert "Checking automatically" not in _main(pages["waiting"])
    assert _text_of(_main(pages["waiting"])).count("checks automatically") == 1
    path = CONTINUE.format(".+", ".+")
    assert _buttons(pages["waiting"]) == [
        ("a", "button secondary", "Check again"),
        ("a", "button secondary", f"Return to {APP}"),
    ]
    assert re.search(
        rf'<a class="button secondary" href="{path}\?n=1">Check again</a>',
        _main(pages["waiting"]),
    )
    # The page that stopped checking does not pretend to be checking.
    final = pages["waiting-final"]
    assert "spinner" not in _main(final) and "http-equiv" not in final.content.decode()
    assert _buttons(final) == [
        ("a", "button primary", f"Return to {APP}"),
        ("a", "button secondary", "Try again"),
    ]


# --- round 5: trust and state ----------------------------------------------

STATUS = {
    "expired": "clock",
    "used": "used",
    "stopped": "pause",
    "stopped-nameless": "pause",
    "refused": "error",
    "waiting": "wait",
    "waiting-final": "error",
    "success": "ok",
    "declined": "neutral",
    "other-browser": "error",
}


def test_every_page_says_it_is_secured_by_future_agi_and_shows_its_state(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    for kind, response in pages.items():
        body = response.content.decode()
        footer = re.search(r'<footer class="trust">(.*?)</footer>', body, re.S)
        assert footer, kind
        assert "Secured by Future AGI" in _text_of(footer.group(1)), kind
        # The product's own policies, the addresses its sign-in page links.
        assert '<a href="https://futureagi.com/privacy"' in footer.group(1), kind
        assert '<a href="https://futureagi.com/terms"' in footer.group(1), kind
        # One status mark per result page, drawn inline; none on the pages
        # that ask.
        marks = re.findall(r'<div class="status (\w+)"', body)
        assert marks == ([STATUS[kind]] if kind in STATUS else []), kind
        if kind in STATUS and kind != "waiting":
            status = body.split(f'<div class="status {STATUS[kind]}"', 1)[1]
            assert status.split("</div>", 1)[0].count("<svg") == 1, kind
        assert "font-weight:600" in body.split("h1{", 1)[1].split("}", 1)[0], kind


# --- round 5: nothing is fetched ---------------------------------------------


def test_every_page_keeps_its_policy_and_draws_everything_inline(
    organization, backend, vendor, monkeypatch
):
    from agentcc.views.hosted_connect import _PAGE_HEADERS

    pages = _every_page(organization, backend, vendor, monkeypatch)

    assert _PAGE_HEADERS["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    )
    for kind, response in pages.items():
        body = response.content.decode()
        scripted = kind in ("used", "stopped-nameless")
        if scripted:
            # The pages with a script (the Copy chip, the Close button): only
            # it runs, under this response's own nonce, and the policy is
            # otherwise the same.
            _assert_a_page(response)
            body = re.sub(
                r"<script nonce=\"[\w-]+\">.*?</script>", "", body, flags=re.S
            )
        for name, value in _PAGE_HEADERS.items():
            if scripted and name == "Content-Security-Policy":
                assert re.fullmatch(
                    r"default-src 'none'; style-src 'unsafe-inline'; "
                    r"script-src 'nonce-[\w-]+'; frame-ancestors 'none'",
                    response[name],
                )
                continue
            assert response[name] == value, (kind, name)
        lowered = body.lower()
        for banned in (
            "<script",
            "src=",
            "url(",
            "@import",
            "<img",
            "<link",
            "<iframe",
            "<object",
            "<embed",
            "srcset",
        ):
            assert banned not in lowered, (kind, banned)
        # The only addresses on a page are links a person follows (and the SVG
        # namespace a catalog mark declares): nothing is loaded from anywhere.
        rest = re.sub(r'<a [^>]*href="[^"]*"', "<a", body)
        rest = rest.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http://" not in rest and "https://" not in rest, kind
        # Its marks are inline SVG, not images.
        assert "<svg" in _main(response), kind


def test_the_two_monograms_never_share_a_colour(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    for kind in NAMED_PAGES:
        colours = re.findall(r'<span class="mono (c\d)"', _main(pages[kind]))
        assert len(colours) == 2 and colours[0] != colours[1], (kind, colours)


def test_the_continue_page_repeats_that_the_app_can_disconnect(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    main = _main(pages["continue"])
    assert f"You can disconnect anytime from {APP}." in _text_of(main)
    assert _buttons(pages["continue"]) == [
        ("button", "primary", f"Continue to {HOST}"),
        ("a", "button secondary", "Cancel"),
    ]


# --- round 8: who holds the access, the account, and a way to try again ------


def _callback_page(ok, reason="connected", **fields):
    """The end user's callback page for a synthetic completion. Fields the
    completion may not carry yet are read with a default by the page."""
    from types import SimpleNamespace

    from agentcc.views.mcp_connect import _end_user_callback_page

    values = {
        "ok": ok,
        "reason": reason,
        "end_user_org": APP,
        "end_user_server": "E2E Echo Sign-in",
        "end_user_icon": None,
        "return_to": f"{RETURN_ORIGIN}/",
    }
    values.update(fields)
    return _end_user_callback_page(SimpleNamespace(**values), 200 if ok else 400)


RETRY = f"/agentcc/hosted-connect/{uuid.uuid4()}/{uuid.uuid4()}/continue/"


def test_the_success_page_names_the_account_and_who_holds_the_access():
    page = _callback_page(True, end_user_account="s***@example.test")

    main = _main(page)
    assert "<p>Connected as <strong>s***@example.test</strong>.</p>" in main
    # One plain line: what the app can do now, and where to undo it.
    assert (
        f"{APP} can now use your E2E Echo Sign-in account. To disconnect later, "
        f"go to {APP}." in _inline_text(main)
    )
    assert "password" not in _inline_text(main)
    assert "holds" not in main and "keeps the access" not in main
    assert "act for you" not in main
    # The vendor's name keeps its hyphenated word whole.
    assert 'your E2E Echo <span class="nobr">Sign-in</span> account' in main
    assert f"You can disconnect anytime from {APP}." not in _inline_text(main)
    assert "close this window" not in main
    # No end-user disconnect page exists: no link for it.
    assert "disconnect" not in "".join(re.findall(r"<a [^>]*>", main))
    # One way on, then the fallback, after the actions.
    assert main.count("<a ") == 1
    assert _buttons(page) == [("a", "button primary", f"Return to {APP}")]
    tail = main.split('<div class="actions">', 1)[1].split("</div>", 1)[1]
    assert tail == '<p class="muted">You can close this tab.</p>'
    assert 'class="ident"' in main and "ident off" not in main


def test_the_success_page_escapes_the_account_and_omits_it_when_unknown():
    page = _callback_page(True, end_user_account="<b>x</b>***")
    assert "Connected as <strong>&lt;b&gt;x&lt;/b&gt;***</strong>." in _main(page)

    unknown = _callback_page(True)
    assert "Connected as" not in _main(unknown)

    stays = _callback_page(True, return_to="")
    main = _main(stays)
    assert _buttons(stays) == [] and "<a " not in main
    assert main.endswith('<p class="muted">You can close this tab.</p>')


def test_a_declined_sign_in_whose_link_can_continue_offers_to_try_again():
    page = _callback_page(False, "denied", end_user_retry=RETRY)

    main = _main(page)
    assert "Not connected" in main
    paragraphs = [
        _inline_text(found)
        for found in re.findall(r"<p(?: [^>]*)?>(.*?)</p>", main, re.S)
    ]
    # One line, the right way round; the buttons say what to do next.
    assert paragraphs[1:] == [
        f"You chose not to let {APP} access your E2E Echo Sign-in account.",
    ]
    assert "declined" not in main and "change your mind" not in main
    assert "choose Connect" not in main
    assert f'<form method="post" action="{RETRY}">' in main
    # Back to the app leads; Try again is the second, quieter choice.
    assert _buttons(page) == [
        ("a", "button primary", f"Return to {APP}"),
        ("button", "secondary", "Try again"),
    ]
    assert "Try again with" not in main
    assert '<div class="ident off">' in main


def test_a_declined_sign_in_without_a_way_on_keeps_one_return_button():
    for retry in ("", "https://elsewhere.example.test/x", "/agentcc/other/"):
        page = _callback_page(False, "denied", end_user_retry=retry)
        assert "<form" not in _main(page), retry
        assert _buttons(page) == [("a", "button primary", f"Return to {APP}")]
    # Only a declined sign-in tries again in place.
    other = _callback_page(False, "expired", end_user_retry=RETRY)
    assert "<form" not in _main(other)


def test_every_not_connected_callback_page_mutes_the_joint():
    for reason in ("denied", "expired", "browser_mismatch", "exchange_failed"):
        main = _main(_callback_page(False, reason))
        assert main.startswith('<div class="ident off">'), reason
    style = _callback_page(False, "denied").content.decode()
    assert ".ident.off .joint{opacity:.35}" in style
    assert ".ident.off .joint~*{filter:grayscale(1)" in style


def test_a_hyphenated_name_never_breaks_at_its_hyphen():
    page = _callback_page(True, end_user_org="Acme Check-in Travel")

    body = page.content.decode()
    heading = re.search(r"<h1>(.*?)</h1>", body).group(1)
    assert '<span class="nobr">Check-in</span>' in heading
    assert '<span class="nobr">Sign-in</span>' in heading
    # What a browser shows is unchanged.
    assert (
        _inline_text(heading) == "Acme Check-in Travel is connected to E2E Echo Sign-in"
    )
    assert (
        "<title>Acme Check-in Travel is connected to E2E Echo Sign-in</title>" in body
    )
    # The monogram is drawn from the name's words, not its markup.
    assert '<span class="mono c' in body and ">AC</span>" in body
    assert ".nobr{white-space:nowrap}" in body


def test_titles_use_a_font_stack_with_a_real_semibold(organization, backend):
    link = _link_of(_minted(backend)["url"])

    body = (
        Client()
        .get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        .content.decode()
    )

    style = body.split("<style>", 1)[1].split("</style>", 1)[0]
    assert "system-ui" not in style
    assert "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto," in style
    assert "font-weight:600" in style.split("h1{", 1)[1].split("}", 1)[0]


def test_an_expired_link_says_who_connects_and_that_nothing_was(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    main = _main(pages["expired"])
    assert "<h1>This link has expired</h1>" in main
    # One full-contrast line; nothing muted.
    assert 'class="muted"' not in main
    assert (
        "<p>Nothing was connected. For your security, sign-in links expire after "
        f"a few minutes. Go back to {APP} to get a new one.</p>" in main
    )
    assert _inline_text(main).count("Nothing was connected") == 1


def test_the_continue_page_says_the_vendor_will_ask_to_approve_future_agi(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    main = _main(pages["continue"])
    paragraphs = [
        _inline_text(found) for found in re.findall(r"<p[^>]*>(.*?)</p>", main, re.S)
    ]
    # After the ident row: what the app will be able to do, the line that
    # names what the vendor's page will ask, then the disconnect note.
    assert paragraphs[1:] == [
        f"{APP} will be able to:",
        f"Next, {HOST} will ask you to approve “{APP} (via Future AGI)”. That is "
        "expected.",
        f"Then you'll return to {APP}. You can disconnect anytime from {APP}.",
    ]


def test_the_real_success_and_decline_pages_carry_the_round_8_lines(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    success = _main(pages["success"])
    assert success.endswith('<p class="muted">You can close this tab.</p>')
    assert (
        f"{APP} can now use your {HOST} account. To disconnect later, go to {APP}."
        in _inline_text(success)
    )
    assert success.count("<a ") == 1
    for kind in ("declined", "other-browser"):
        assert _main(pages[kind]).startswith('<div class="ident off">'), kind
    # A declined sign-in offers Try again only while its link can continue
    # (the completion decides), and it always leads back to the app.
    declined = _buttons(pages["declined"])
    assert declined in (
        [("a", "button primary", f"Return to {APP}")],
        [
            ("a", "button primary", f"Return to {APP}"),
            ("button", "secondary", "Try again"),
        ],
    )
    assert f"You chose not to let {APP} access your {HOST} account." in _inline_text(
        _main(pages["declined"])
    )
    assert "has no access to it" not in _inline_text(_main(pages["declined"]))
    if len(declined) == 2:
        assert re.search(
            r'<form method="post" action="/agentcc/hosted-connect/[^"]+/continue/">',
            _main(pages["declined"]),
        )


# --- round 9: a waiting page that backs off, one definite state per page ------


def _opened_as(organization, backend, name=APP):
    organization.display_name = name
    organization.save(update_fields=["display_name"])
    browser, link = _opened(backend, organization)
    return browser, link, CONTINUE.format(organization.pk, link.pk)


def test_the_waiting_page_backs_off_for_about_a_minute_without_a_script(
    organization, backend
):
    from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState

    browser, link, path = _opened_as(organization, backend)
    assert WAIT_DELAYS == (2, 2, 3, 3, 4, 5, 6, 8, 8, 9, 10)
    assert sum(WAIT_DELAYS) == 60

    for tries, delay in enumerate(WAIT_DELAYS):
        page = browser.get(path, {"n": str(tries)}, **BROWSER)
        assert page.status_code == 200, tries
        body = page.content.decode()
        assert (
            f'<meta http-equiv="refresh" content="{delay};url={path}?n={tries + 1}">'
            in body
        ), tries
        label = "Keep waiting" if sum(WAIT_DELAYS[:tries]) >= 10 else "Check again"
        assert f'href="{path}?n={tries + 1}">{label}</a>' in body, tries
        assert "<script" not in body.lower()
    # A bad or negative count starts from the beginning; a large one is the end.
    for wrong in ("", "x", "-4", "1.5"):
        body = browser.get(path, {"n": wrong}, **BROWSER).content.decode()
        assert f'content="2;url={path}?n=1"' in body, wrong
    first = browser.get(path, **BROWSER).content.decode()
    assert f'content="2;url={path}?n=1"' in first
    for late in (str(len(WAIT_DELAYS)), "999"):
        body = browser.get(path, {"n": late}, **BROWSER).content.decode()
        assert "http-equiv" not in body, late
        assert f"{APP} didn't finish connecting" in body, late
    # Looking writes nothing.
    row = AgentccEndUserConnectLink.objects.get(pk=link.pk)
    assert row.confirmed_at is None and row.completed_at is None
    assert not AgentccMCPConnectState.objects.filter(link=link).exists()


def test_the_waiting_page_says_what_it_waits_for_in_the_persons_words(
    organization, backend
):
    browser, _, path = _opened_as(organization, backend)

    page = browser.get(path, **BROWSER)

    main = _main(page)
    assert f"<h1>Waiting for {APP} to finish connecting…</h1>" in main
    assert (
        "<p>This usually takes a few seconds. This page checks automatically and "
        "moves on by itself.</p>" in main
    )
    assert "Checking automatically" not in main
    assert '<div class="status wait">' in main
    text = _text_of(main).lower()
    for setup in ("own server", "checks each connection", "server", "developer"):
        assert setup not in text, setup
    assert "<form" not in main


def test_the_waiting_page_stops_after_the_last_look_and_offers_two_ways_on(
    organization, backend
):
    browser, _, path = _opened_as(organization, backend)

    final = browser.get(path, {"n": str(len(WAIT_DELAYS))}, **BROWSER)

    assert final.status_code == 200
    main = _main(final)
    assert "http-equiv" not in final.content.decode()
    assert f"<h1>{APP} didn't finish connecting</h1>" in main
    assert '<div class="status error">' in main
    assert (
        f"<p>{APP} didn't confirm this connection, so nothing was connected. Go "
        f"back to {APP} and start again, or try again here.</p>" in main
    )
    assert _buttons(final) == [
        ("a", "button primary", f"Return to {APP}"),
        ("a", "button secondary", "Try again"),
    ]
    assert f'<a class="button primary" href="{RETURN_ORIGIN}/">' in main
    # Try again starts the wait over: the same page, with no count.
    assert f'<a class="button secondary" href="{path}">Try again</a>' in main


def test_the_last_waiting_page_without_a_way_back_makes_try_again_primary(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    browser, _, path = _opened_as(organization, backend)
    monkeypatch.setattr(views, "_return_url", lambda link: "")

    final = browser.get(path, {"n": str(len(WAIT_DELAYS))}, **BROWSER)

    assert _buttons(final) == [("a", "button primary", "Try again")]
    assert f'<a class="button primary" href="{path}">Try again</a>' in _main(final)


def test_a_stale_waiting_form_post_goes_back_to_the_waiting_page(
    organization, backend, vendor
):
    from agentcc.models.mcp_upstream_oauth import AgentccMCPConnectState
    from agentcc.views.hosted_connect import _PAGE_HEADERS

    browser, link, path = _opened_as(organization, backend)

    posted = browser.post(path, **BROWSER)

    assert posted.status_code == 303
    assert posted["Location"] == path
    for name, value in _PAGE_HEADERS.items():
        assert posted[name] == value, name
    assert not AgentccMCPConnectState.objects.filter(link=link).exists()
    assert vendor.requests == []
    assert "Waiting for" in _text(browser.get(posted["Location"], **BROWSER))


def test_a_confirmed_link_moves_on_to_the_continue_page_at_any_count(
    organization, backend
):
    browser, link, path = _opened_as(organization, backend)
    _confirm(backend, link)

    for tries in ("0", "3", str(len(WAIT_DELAYS)), "999", "x"):
        page = browser.get(path, {"n": tries}, **BROWSER)
        assert page.status_code == 200, tries
        body = page.content.decode()
        assert "http-equiv" not in body, tries
        assert f"ask you to approve “{APP} (via Future AGI)”" in _text(page), tries
        # It still never starts the vendor's sign-in without a click.
        assert f'<form method="post" action="{path}">' in body, tries
        assert "Location" not in page


def test_the_continue_page_says_where_the_person_returns(organization, backend):
    browser, link, path = _opened_as(organization, backend)
    _confirm(backend, link)

    main = _main(browser.get(path, **BROWSER))

    assert (
        f"will ask you to approve “{APP} (via Future AGI)”. That is expected.</p>"
        in main
    )
    assert (
        f'<p class="muted">Then you\'ll return to {APP}. You can disconnect '
        f"anytime from {APP}.</p>" in main
    )


def _reused(organization, backend):
    organization.display_name = APP
    organization.save(update_fields=["display_name"])
    minted = _minted(backend, external_user_id=EXTERNAL)
    link = _link_of(minted["url"])
    _open(organization.pk, link)
    return link


def test_a_reused_link_whose_user_is_connected_says_so(organization, backend):
    from agentcc.tests.test_hosted_connect_end_user_accounts import _connected

    link = _reused(organization, backend)
    _connected(organization, EXTERNAL)

    page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert page.status_code == 403
    main = _main(page)
    assert "<h1>You're already connected</h1>" in main
    assert '<div class="status ok">' in main
    assert (
        f"<p>Your {_nw_host()} account is connected to {APP}. This link was "
        "already used, so there's nothing more to do.</p>" in main
    )
    assert _buttons(page) == [("a", "button primary", f"Return to {APP}")]
    assert "If you just connected" not in main and "If not" not in main
    # Since when, from the connection the server holds.
    today = timezone.now()
    assert (
        f'<p class="muted">Connected since {today:%B} {today.day}, {today.year}.</p>'
        in main
    )
    assert "reference ID" not in main and "<script" not in page.content.decode()


def _nw_host():
    return f'<span class="nw">{HOST}</span>'


def test_a_reused_link_whose_user_is_not_connected_says_to_get_a_new_link(
    organization, backend
):
    from agentcc.tests.test_hosted_connect_end_user_accounts import _connected

    link = _reused(organization, backend)
    # Another end user's connection, and this user's revoked one, do not count.
    _connected(organization, "someone-else")
    mine = _connected(organization, EXTERNAL)
    mine.status = "revoked"
    mine.save(update_fields=["status"])

    page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert page.status_code == 403
    main = _main(page)
    assert "<h1>This link was already used</h1>" in main
    # A real broken-link mark, drawn inline, tinted like an error.
    status = re.search(r'<div class="status used">(.*?)</div>', main, re.S)
    assert status and status.group(1).count("<svg") == 1
    assert status.group(1).count("<path") == 4
    assert ".status.error,.status.used{" in page.content.decode()
    assert (
        f"<p>Your {_nw_host()} account isn't connected yet. Sign-in links work "
        f"only once, so go back to {APP} to get a new link.</p>" in main
    )
    assert _buttons(page) == [
        ("a", "button primary", f"Return to {APP}"),
        ("button", "copy", "Copy"),
    ]
    assert "If you just connected" not in main
    assert "Connected since" not in main


def test_a_reused_link_is_not_connected_when_the_lookup_fails(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    link = _reused(organization, backend)

    def broken(*args, **kwargs):
        raise RuntimeError("database away")

    # Only this page's lookup fails; the link check reads as before.
    failing = type("Failing", (), {"objects": type("M", (), {"filter": broken})()})
    monkeypatch.setattr(views, "Credential", failing)
    page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    assert page.status_code == 403
    assert "<h1>This link was already used</h1>" in _main(page)


def test_the_start_button_says_where_it_goes_next(organization, backend, config):
    organization.display_name = APP
    organization.save(update_fields=["display_name"])

    def label():
        link = _link_of(_minted(backend)["url"])
        page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
        found = re.search(
            r'<button type="submit" class="primary">(.*?)</button>',
            page.content.decode(),
        )
        return _inline_text(found.group(1))

    assert label() == f"Continue to {HOST} sign-in"
    servers = config.mcp["servers"]
    for title, expected in (
        ("E2E Echo Sign-in", "Continue to E2E Echo Sign-in"),
        ("Acme sign in", "Continue to Acme sign in"),
        ("Acme SIGNIN", "Continue to Acme SIGNIN"),
        ("Acme Docs", "Continue to Acme Docs sign-in"),
        ("Signing", "Continue to Signing sign-in"),
    ):
        servers[SERVER_ID]["title"] = title
        config.save(update_fields=["mcp"])
        assert label() == expected, title


def test_a_declined_sign_in_without_a_retry_or_a_vendor_name_keeps_its_lines():
    page = _callback_page(False, "denied", end_user_retry="")
    main = _main(page)
    assert (
        f"<p>You chose not to let {APP} access your E2E Echo "
        '<span class="nobr">Sign-in</span> account.</p>' in main
    )
    assert (
        f'<p class="muted">To connect later, go back to {APP} and choose '
        "Connect.</p>" in main
    )
    assert "change your mind" not in main

    nameless = _callback_page(False, "denied", end_user_server="", end_user_retry=RETRY)
    assert f"<p>You chose not to let {APP} access your account.</p>" in _main(nameless)
    assert ("button", "secondary", "Try again") in _buttons(nameless)


def test_the_end_page_keeps_its_button_order_for_every_other_caller():
    from agentcc.views.hosted_connect import _end_page

    page = _end_page(
        "Not connected",
        "<p>x</p>",
        app=APP,
        return_to=f"{RETURN_ORIGIN}/",
        action=RETRY,
    )
    assert _buttons(page) == [
        ("button", "primary", "Try again"),
        ("a", "button secondary", f"Return to {APP}"),
    ]
    # Asked to lead with the way back, but with no way back the retry leads.
    alone = _end_page(
        "Not connected", "<p>x</p>", app=APP, action=RETRY, action_secondary=True
    )
    assert _buttons(alone) == [("button", "primary", "Try again")]


# --- round 10: plain custody, a way out while waiting, narrow headers --------


def test_the_waiting_page_offers_a_way_back_and_says_when_it_is_slow(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    browser, _, path = _opened_as(organization, backend)

    for tries in range(len(WAIT_DELAYS)):
        page = browser.get(path, {"n": str(tries)}, **BROWSER)
        main = _main(page)
        # A way back to the app the whole time, with the spinner and the
        # automatic look kept.
        assert f'href="{RETURN_ORIGIN}/">Return to {APP}</a>' in main, tries
        assert '<span class="spinner"' in main and "http-equiv" in page.content.decode()
        # About ten seconds in (each look reloads the page) it says it is
        # still waiting, and the way back leads.
        slow = sum(WAIT_DELAYS[:tries]) >= views.SLOW_AFTER
        assert (f"<h1>Still waiting for {APP}</h1>" in main) == slow, tries
        assert ("Keep waiting" in main) == slow, tries
        assert ("Check again" in main) == (not slow), tries
        assert "taking longer than usual" not in main, tries
        assert "<script" not in page.content.decode().lower()
    assert views.SLOW_AFTER == 10 and sum(WAIT_DELAYS[:4]) == 10

    # With nowhere to send the person back, only Check again.
    monkeypatch.setattr(views, "_return_url", lambda link: "")
    page = browser.get(path, **BROWSER)
    assert _buttons(page) == [("a", "button secondary", "Check again")]


def test_a_used_link_shows_a_reference_with_a_copy_chip(organization, backend):
    from agentcc.views.hosted_connect import _reference_id

    link = _reused(organization, backend)
    row = AgentccEndUserConnectLink.objects.get()

    first = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    second = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)

    reference = _reference_id(row)
    assert re.fullmatch(r"HC-[0-9A-F]{8}", reference)
    assert reference == "HC-" + row.pk.hex[:8].upper()
    main = _main(first)
    assert (
        f'<p class="muted ref">If you contact {APP} for help, quote this '
        f'reference ID: <code id="ref">{reference}</code> '
        '<button type="button" class="copy" aria-label="Copy reference ID" '
        "hidden>Copy</button></p>" in main
    )
    # It follows the Return button; no support line, since none is known.
    assert main.index(f"Return to {APP}") < main.index("reference ID")
    assert "support" not in main.lower()
    # The Copy chip shows only when the page's script can copy; the script
    # runs under a nonce made for each response.
    for page in (first, second):
        _assert_a_page(page)
    nonces = [
        re.search(r"'nonce-([\w-]+)'", page["Content-Security-Policy"]).group(1)
        for page in (first, second)
    ]
    assert nonces[0] != nonces[1]
    body = first.content.decode()
    assert "b.hidden=false" in body and "navigator.clipboard" in body
    style = body.split("<style>", 1)[1].split("</style>", 1)[0]
    chip = style.split("button.copy{", 1)[1].split("}", 1)[0]
    # Small to look at, with an invisible tap area around it.
    for rule in (
        "font-size:13px",
        "line-height:1.2",
        "padding:3px 10px",
        "min-height:0",
        "min-width:0",
        "border-radius:6px",
        "position:relative",
    ):
        assert rule in chip, rule
    assert "min-height:44px" not in chip
    assert 'button.copy::after{content:"";position:absolute;inset:-8px}' in style
    assert "[hidden]{display:none!important}" in style


def test_the_header_row_stacks_the_app_and_the_vendor_on_a_narrow_card(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    for kind in NAMED_PAGES:
        row = re.search(r'<p class="ident-name">(.*?)</p>', _main(pages[kind])).group(1)
        assert row == (
            f'<span class="ident-app">{APP}</span>'
            '<span class="ident-sep"> · </span>'
            f'<span class="ident-vendor"><span class="nw">{HOST}</span></span>'
        ), kind
    style = pages["start"].content.decode()
    assert (
        "@media (max-width:480px){.ident-name{display:flex;flex-direction:column}"
        ".ident-sep{display:none}.ident-app,.ident-vendor{display:block;"
        "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}"
    ) in style
    # A spaced vendor name keeps its hyphenated word whole on its own line.
    page = _callback_page(True)
    assert (
        '<span class="ident-vendor">E2E Echo <span class="nobr">Sign-in</span></span>'
        in _main(page)
    )


def test_the_error_mark_is_bold_and_high_contrast_in_both_themes():
    from agentcc.views.hosted_connect import _STYLE

    def luminance(colour):
        channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [
            c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            for c in channels
        ]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    def contrast(a, b):
        low, high = sorted((luminance(a), luminance(b)))
        return (high + 0.05) / (low + 0.05)

    assert ".status.error svg{stroke-width:3}" in _STYLE
    found = re.findall(
        r"\.status\.error,\.status\.used\{--tint:(#[0-9a-f]{6});--tone:(#[0-9a-f]{6})\}",
        _STYLE,
    )
    assert len(found) == 2  # light, then dark
    for tint, tone in found:
        assert contrast(tint, tone) >= 7, (tint, tone)


# --- round 11: a confirmed wait, a slow wait, plain trust lines ---------------


def test_a_confirmed_link_reached_from_the_waiting_page_says_it_was_confirmed(
    organization, backend, vendor
):
    browser, link, path = _opened_as(organization, backend)
    _confirm(backend, link)

    page = browser.get(path, {"n": "1"}, **BROWSER)

    assert page.status_code == 200
    body = page.content.decode()
    main = _main(page)
    assert f"<h1>{APP} confirmed: continuing to {_nw_host()}</h1>" in main
    assert '<div class="status ok">' in main
    # The same lines as the continue page it stands for.
    assert (
        f'<p class="able">{APP} will be able to:</p><ul class="able"><li>Use '
        f"{_nw_host()}'s tools as you</li></ul>"
        f"<p>Next, {_nw_host()} will ask you to approve “{APP} (via Future AGI)”. "
        "That is expected.</p>"
    ) in main
    assert (
        f'<p class="muted">Then you\'ll return to {APP}. You can disconnect '
        f"anytime from {APP}.</p>" in main
    )
    # Still a click: one primary submit in the same form, Cancel second.
    assert _buttons(page) == [
        ("button", "primary", f"Continue to {HOST}"),
        ("a", "button secondary", "Cancel"),
    ]
    assert f'<form method="post" action="{path}">' in main
    assert "http-equiv" not in body and "<script" not in body.lower()
    assert vendor.requests == []
    assert not AgentccMCPConnectState.objects.filter(link=link).exists()


def test_a_confirmed_link_reached_directly_keeps_the_continue_page(
    organization, backend
):
    browser, link, path = _opened_as(organization, backend)
    _confirm(backend, link)

    page = browser.get(path, **BROWSER)

    main = _main(page)
    heading = f"<h1>{APP} uses Future AGI to connect your {_nw_host()} account"
    assert heading in main
    assert "confirmed: continuing" not in main
    assert '<div class="status' not in main
    assert f"<p>Next, {_nw_host()} will ask you to approve “{APP} (via" in main


def test_a_confirmed_link_without_a_way_back_says_to_close_the_page(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    browser, link, path = _opened_as(organization, backend)
    _confirm(backend, link)
    monkeypatch.setattr(views, "_return_url", lambda link: "")

    main = _main(browser.get(path, {"n": "3"}, **BROWSER))

    assert "confirmed: continuing to" in main
    assert '<p class="muted">To stop, close this page.</p>' in main
    assert ">Cancel<" not in main


def test_a_slow_wait_leads_with_the_way_back_and_keeps_checking(organization, backend):
    browser, _, path = _opened_as(organization, backend)

    page = browser.get(path, {"n": "4"}, **BROWSER)

    body = page.content.decode()
    main = _main(page)
    assert f"<h1>Still waiting for {APP}</h1>" in main
    assert (
        f'<p role="status">{APP} hasn\'t confirmed yet. You can wait here or go '
        "back; nothing has been connected.</p>" in main
    )
    assert '<p class="muted">This page keeps checking by itself.</p>' in main
    assert _buttons(page) == [
        ("a", "button primary", f"Return to {APP}"),
        ("a", "button secondary", "Keep waiting"),
    ]
    assert f'<a class="button secondary" href="{path}?n=5">Keep waiting</a>' in main
    assert f'<meta http-equiv="refresh" content="4;url={path}?n=5">' in body
    assert '<div class="status wait"><span class="spinner"' in main
    assert "taking longer than usual" not in main and "Check again" not in main


def test_a_slow_wait_without_a_way_back_says_to_wait_or_close(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    browser, _, path = _opened_as(organization, backend)
    monkeypatch.setattr(views, "_return_url", lambda link: "")

    page = browser.get(path, {"n": "6"}, **BROWSER)

    main = _main(page)
    assert (
        f'<p role="status">{APP} hasn\'t confirmed yet. You can wait here, or '
        "close this page; nothing has been connected.</p>" in main
    )
    assert _buttons(page) == [("a", "button primary", "Keep waiting")]


def test_the_first_waiting_pages_and_the_last_are_unchanged(organization, backend):
    browser, _, path = _opened_as(organization, backend)

    for tries in range(4):
        page = browser.get(path, {"n": str(tries)}, **BROWSER)
        main = _main(page)
        assert f"<h1>Waiting for {APP} to finish connecting…</h1>" in main, tries
        assert _buttons(page) == [
            ("a", "button secondary", "Check again"),
            ("a", "button secondary", f"Return to {APP}"),
        ], tries
        assert "Still waiting" not in main and 'role="status"' not in main
    final = browser.get(path, {"n": str(len(WAIT_DELAYS))}, **BROWSER)
    assert f"<h1>{APP} didn't finish connecting</h1>" in _main(final)
    assert _buttons(final) == [
        ("a", "button primary", f"Return to {APP}"),
        ("a", "button secondary", "Try again"),
    ]


def test_the_success_page_says_what_the_app_can_do_now_in_one_line():
    page = _callback_page(True)
    paragraphs = [
        _inline_text(found)
        for found in re.findall(r"<p(?: [^>]*)?>(.*?)</p>", _main(page), re.S)
    ]
    assert paragraphs[1:] == [
        f"{APP} can now use your E2E Echo Sign-in account. To disconnect later, "
        f"go to {APP}.",
        "You can close this tab.",
    ]
    nameless = _main(_callback_page(True, end_user_server=""))
    assert (
        f"<p>{APP} can now use your account. To disconnect later, go to {APP}.</p>"
        in nameless
    )


def test_a_stopped_preview_with_no_app_offers_to_close_the_page(
    organization, backend, vendor, monkeypatch
):
    pages = _every_page(organization, backend, vendor, monkeypatch)

    page = pages["stopped-nameless"]
    body = _assert_a_page(page)
    main = _main(page)
    assert "<h1>Account connections are paused</h1>" in main
    assert (
        '<div class="actions"><button type="button" class="primary" id="close" '
        "hidden>Close this page</button></div>" in main
    )
    # Without script the button stays hidden and this line still says it.
    assert '<p class="muted" id="close-hint">You can close this page.</p>' in main
    script = re.search(r"<script nonce=\"[\w-]+\">(.*?)</script>", body, re.S)
    assert script
    assert "window.close()" in script.group(1)
    assert "b.hidden=false" in script.group(1) and "h.hidden=true" in script.group(1)
    assert "You can close this tab now." in script.group(1)
    assert "300" in script.group(1)
    # The named page is unchanged: no script, its one way back.
    assert "<script" not in pages["stopped"].content.decode()


def test_the_muted_row_stays_legible_in_dark_mode():
    from agentcc.views.hosted_connect import _STYLE

    assert ".ident.off .joint{opacity:.35}" in _STYLE
    assert ".ident.off .joint~*{filter:grayscale(1);opacity:.5}" in _STYLE
    assert (
        "@media (prefers-color-scheme:dark){.ident.off .joint{opacity:.7}"
        ".ident.off .joint~*{opacity:.85}}"
    ) in _STYLE


# --- round 12: what the vendor will ask, what the app can do, where to undo --

APPROVE = (
    f"Next, {HOST} will ask you to approve “{APP} (via Future AGI)”. That is expected."
)


def _start_main(organization, backend, name=APP):
    organization.display_name = name
    organization.save(update_fields=["display_name"])
    link = _link_of(_minted(backend)["url"])
    page = Client().get(HOSTED.format(organization.pk), {"link": link}, **BROWSER)
    assert page.status_code == 200
    _assert_a_page(page)
    return _main(page)


@pytest.mark.parametrize("client_kind", ["org", "platform", "declared", "cimd", "dcr"])
@pytest.mark.parametrize("after_waiting", [False, True], ids=["direct", "confirmed"])
def test_the_continue_page_names_what_the_vendor_will_ask_to_approve(
    organization, user, backend, vendor, monkeypatch, client_kind, after_waiting
):
    # Advertising these options does not make a pre-registered client the
    # app's metadata client. Also exercise CIMD taking precedence over DCR.
    vendor.cimd = client_kind != "dcr"
    vendor.dcr = True
    if client_kind == "org":
        _org_client(organization, user)
    elif client_kind in ("platform", "declared"):
        chosen = connect_clients.Client(
            "synthetic-preregistered",
            connect_clients.PLATFORM if client_kind == "platform" else connect_clients.ORG,
            connect_clients.BASIC,
        )
        def choose(*args, cimd, dcr, **kwargs):
            # A declared flow must not fall through to public discovery.
            if client_kind == "declared" and (cimd or dcr):
                return None
            return chosen

        monkeypatch.setattr(connect_clients, "choose", choose)
        if client_kind == "declared":
            pilot = Pilot(
                app_id=SERVER_ID,
                client_group=SERVER_ID,
                issuer=ISSUER,
                authorize_url=ISSUER + "/authorize",
                token_url=ISSUER + "/token",
                revocation_url="",
                scopes=("mcp",),
                authorize_params=(),
            )
            monkeypatch.setattr(
                connector_org_app_oauth, "is_org_app_server", lambda entry: True
            )
            monkeypatch.setattr(connector_org_app_oauth, "declared", lambda entry: pilot)
    else:
        AgentccMCPRegistrationHost.objects.create(
            organization=organization, server_id=SERVER_ID, host="auth.vendor.example"
        )

    browser, link, path = _opened_as(organization, backend)
    assert _confirm(backend, link).status_code == 200

    page = browser.get(path, {"n": "2"} if after_waiting else {}, **BROWSER)
    assert page.status_code == 200
    main = _main(page)
    text = _inline_text(main)
    own_app = client_kind in ("cimd", "dcr")
    if own_app:
        expected = APPROVE
        assert "That's expected" not in main and "which connects" not in main
    else:
        verb = "will now ask" if after_waiting else "will ask"
        expected = (
            f"{HOST} {verb} you to approve Future AGI, which connects your "
            f"account for {APP}. That's expected."
        )
    assert text.count(expected) == 1
    assert (APPROVE in text) == own_app
    assert text.index(expected) < text.index(f"Continue to {HOST}")

    # Rendering the copy must not contact the vendor, even for discovery.
    assert vendor.requests == []
    assert not AgentccMCPUpstreamClient.objects.filter(
        app_organization=organization
    ).exists()
    assert not AgentccMCPConnectState.objects.filter(link=link).exists()

    assert browser.post(path).status_code == 302
    state = AgentccMCPConnectState.objects.get(link=link)
    assert state.client_kind == ("org" if client_kind == "declared" else client_kind)
    assert state.redirect_uri == (
        connect.hosted_callback_url() if own_app else connect.callback_url()
    )


def test_the_start_and_continue_pages_say_what_the_app_will_be_able_to_do(
    organization, backend
):
    able = (
        f'<p class="able">{APP} will be able to:</p>'
        f'<ul class="able"><li>Use {_nw_host()}\'s tools as you</li></ul>'
    )
    assert able in _start_main(organization, backend)

    browser, link, path = _opened_as(organization, backend)
    _confirm(backend, link)
    main = _main(browser.get(path, **BROWSER))
    assert main.count(able) == 1
    # The list comes first, then the line about the vendor's page.
    assert main.index(able) < main.index(f"<p>Next, {_nw_host()}")


def test_known_scopes_read_in_words_and_others_by_their_escaped_names(
    organization, backend, monkeypatch
):
    from agentcc.views import hosted_connect as views

    monkeypatch.setattr(
        views.connector_catalog,
        "requested_scopes",
        lambda entry: ("mcp", "offline_access", "<b>x</b>", "mcp", "email"),
    )

    main = _start_main(organization, backend)

    able = re.search(r'<ul class="able">(.*?)</ul>', main, re.S).group(1)
    assert re.findall(r"<li>(.*?)</li>", able) == [
        f"Use {_nw_host()}'s tools as you",
        "Stay connected until you disconnect",
        "&lt;b&gt;x&lt;/b&gt;",
        "See your email address",
    ]
    assert "<b>x</b>" not in main


def test_a_long_scope_list_stays_short(organization, backend, monkeypatch):
    from agentcc.views import hosted_connect as views

    scopes = tuple(f"read:thing{n}" for n in range(9))
    monkeypatch.setattr(
        views.connector_catalog, "requested_scopes", lambda entry: scopes
    )

    able = re.search(
        r'<ul class="able">(.*?)</ul>', _start_main(organization, backend), re.S
    ).group(1)
    assert re.findall(r"<li>(.*?)</li>", able) == [*scopes[:5], "And 4 more"]


def test_the_scope_lines_name_the_vendor_as_an_owner():
    from agentcc.views.hosted_connect import _approve_line, _scope_lines

    assert _scope_lines((), "Acme Docs") == ["Use Acme Docs' tools as you"]
    assert _scope_lines(("profile",), "E2E Echo") == ["See your E2E Echo profile"]
    # Six fit; a seventh would be the count line, so six are all shown.
    six = tuple(f"s{n}" for n in range(6))
    assert _scope_lines(six, "V") == list(six)
    # An app with no name: the vendor's consent names the client Future AGI.
    assert _approve_line("", "V") == (
        "<p>Next, V will ask you to approve “Future AGI”. That is expected.</p>"
    )


def test_an_app_name_with_markup_or_quotes_stays_escaped_on_every_new_line(
    organization, backend
):
    name = 'Acme "<script>alert(1)</script>" O\'Travel'
    escaped = "Acme &quot;&lt;script&gt;alert(1)&lt;/script&gt;&quot; O&#x27;Travel"

    start = _start_main(organization, backend, name)
    assert f'<p class="able">{escaped} will be able to:</p>' in start
    assert f"so neither {escaped} nor Future AGI sees your password" in start
    assert "<script>" not in start

    browser, link, path = _opened_as(organization, backend, name)
    _confirm(backend, link)
    page = browser.get(path, **BROWSER)
    body = _assert_a_page(page)
    assert "<script" not in body
    assert (
        f"<p>Next, {_nw_host()} will ask you to approve “{escaped} (via Future "
        "AGI)”. That is expected.</p>"
    ) in _main(page)
    assert f'<p class="able">{escaped} will be able to:</p>' in _main(page)

    done = _main(_callback_page(True, end_user_org=name))
    assert "<script>" not in done
    assert f"To disconnect later, go to {escaped}.</p>" in done


def test_the_success_page_says_where_to_disconnect_without_a_link():
    main = _main(_callback_page(True))

    assert f"To disconnect later, go to {APP}." in _inline_text(main)
    # The app is where; Future AGI has no page an end user can reach.
    assert "disconnect" not in "".join(re.findall(r"<a [^>]*>", main))
    assert "Future AGI" not in _inline_text(main)


def test_the_new_lines_wrap_on_a_narrow_card_in_both_themes():
    from agentcc.views.hosted_connect import _STYLE

    # A short list with muted bullets, light on the card; its colours are
    # the theme's own, so it reads in dark mode as well.
    assert "p.able{margin:0 0 6px;font-weight:600}" in _STYLE
    assert "ul.able{margin:0 0 16px;padding:0 0 0 22px}" in _STYLE
    assert "ul.able li::marker{color:var(--muted)}" in _STYLE
    able = _STYLE.split("p.able{", 1)[1].split(".trust{", 1)[0]
    # Nothing in them is kept on one line, sized or clipped: they wrap at 390px.
    for banned in ("nowrap", "width", "overflow", "#"):
        assert banned not in able, banned
