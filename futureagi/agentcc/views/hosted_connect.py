"""Hosted connect for an app's own end users, slice 1
(agentcc/docs/HOSTED-CONNECT-END-USERS.md).

- ``POST /agentcc/connect-links/`` mints a single-use link for one of the
  organization's end users. An org API key only: a browser session is a
  person, never the organization's backend, and is refused.
- ``GET /agentcc/hosted-connect/<org_id>/start/?link=`` is the hosted start
  page: it checks the link and writes nothing. ``POST`` to the same path
  (its Continue button, ``link`` in the form) consumes the link. Neither
  needs a Future AGI sign-in or runs an authenticator. Every failure answers
  one and the same refusal.
"""

import html
import os
import re
import secrets

import structlog
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import BasePermission
from rest_framework.views import APIView

from accounts.authentication import APIKeyAuthentication
from agentcc.models.mcp_credential import AgentccMCPCredential as Credential
from agentcc.permissions import may_change_gateway
from agentcc.serializers.contracts import AgentccErrorResponseSerializer
from agentcc.serializers.hosted_connect import (
    HostedConnectConfirmRequestSerializer,
    HostedConnectConfirmResponseSerializer,
    HostedConnectLinkRequestSerializer,
    HostedConnectLinkResponseSerializer,
    HostedConnectSettingsResponseSerializer,
    HostedConnectSettingsSerializer,
)
from agentcc.services import connector_icon, hosted_connect
from agentcc.services import mcp_upstream_oauth as connect
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_errors import build_error_envelope
from tfc.utils.general_methods import GeneralMethods

logger = structlog.get_logger(__name__)

API_KEY_TYPES = frozenset({"user"})
# On when unset, now that the confirm is bound to the browser that opened the
# link (HOSTED-CONNECT-END-USERS.md, "Connect proof"). Set to anything but
# "true" to turn it off; off, every route answers 404 before authentication and
# touches nothing.
PREVIEW_FLAG_ENV = "AGENTCC_HOSTED_CONNECT_PREVIEW"
# How long the waiting page waits before each look again, in seconds: quick
# at first, then backing off, about a minute in all. After the last one it
# stops and offers a way back and a way to try again.
WAIT_DELAYS = (2, 2, 3, 3, 4, 5, 6, 8, 8, 9, 10)
# After this many seconds of waiting the page says it is taking longer than
# usual (each look reloads it, so the count of looks so far says how long).
SLOW_AFTER = 10


def preview_enabled() -> bool:
    value = os.environ.get(PREVIEW_FLAG_ENV)
    return True if value is None else value.strip().lower() == "true"


def _org_label(org) -> str:
    """The app's name as its end users know it, escaped, for page text
    (``_nobr``)."""
    return _nobr(html.escape(org.display_name or org.name))


def _nobr(name: str) -> str:
    """An escaped name with each hyphenated word kept whole: "Sign-in" never
    breaks at its hyphen. The text a browser shows is unchanged."""
    return re.sub(
        r"\w+(?:-\w+)+", lambda m: f'<span class="nobr">{m.group(0)}</span>', name
    )


def _plain(name: str) -> str:
    """A page name (escaped, maybe with ``_nobr`` spans) as plain text."""
    return html.unescape(re.sub(r"<[^>]+>", "", name)).strip()


PRODUCT = "Future AGI"


def _headline(org_label: str, server: str) -> str:
    """The title of every page that asks or confirms: the app the person came
    from first, then the product doing the connecting."""
    return f"{org_label} uses {PRODUCT} to connect your {server} account"


def _forwarding_warning(org_label: str) -> str:
    return (
        '<p class="note"><strong>Check before you continue.</strong> Only '
        f"continue if you started this from {org_label} yourself. If someone sent "
        "you this link, close this page: continuing would connect your account "
        "to their user, not yours.</p>"
    )


# The forwarded-link line on the unconfirmed continue (waiting) page.
_FORWARDED_LINK_LINE = (
    '<p class="muted">If someone sent you this link, close this page.</p>'
)


def _possessive(name: str) -> str:
    """An escaped name (maybe with ``_nobr``/``_nw`` spans) as an owner:
    "E2E Echo Sign-in's", "Acme Docs'"."""
    return name + ("'" if _plain(name).lower().endswith("s") else "'s")


# Scopes a person reads in words; any other is shown by its own name.
_SCOPE_WORDS = {
    "mcp": "Use {owner} tools as you",
    "openid": "See who you are on {server}",
    "profile": "See your {server} profile",
    "email": "See your email address",
    "offline_access": "Stay connected until you disconnect",
}
# The list stays short: past this many points the rest are counted.
_SCOPES_SHOWN = 5


def _catalog_requested_scopes(entry: dict) -> tuple[str, ...]:
    """Read catalog-declared scopes when connector_catalog is present on this branch."""
    import importlib  # noqa: PLC0415

    try:
        mod = importlib.import_module("agentcc.services.connector_catalog")
    except ImportError:
        return ()
    fn = getattr(mod, "requested_scopes", None)
    if not callable(fn):
        return ()
    scopes = fn(entry)
    return tuple(scopes) if isinstance(scopes, (list, tuple)) else ()


def _scope_lines(scopes, server: str) -> list[str]:
    """What each requested scope lets the app do, in words, in order and each
    said once; no scopes, the access every sign-in gives: the vendor's tools.
    ``server`` is escaped; the lines are HTML."""
    lines: list[str] = []
    for scope in scopes:
        words = _SCOPE_WORDS.get(scope)
        line = (
            words.format(owner=_possessive(server), server=server)
            if words
            else html.escape(scope)
        )
        if line not in lines:
            lines.append(line)
    if not lines:
        lines.append(_SCOPE_WORDS["mcp"].format(owner=_possessive(server)))
    if len(lines) > _SCOPES_SHOWN + 1:
        rest = len(lines) - _SCOPES_SHOWN
        lines = lines[:_SCOPES_SHOWN] + [f"And {rest} more"]
    return lines


def _able_to(org, server_id, server: str) -> str:
    """ "<App> will be able to:" and a short list of what, from the scopes the
    sign-in asks for. The page fetches nothing, so these are the catalog
    record's own scopes (``connector_catalog.requested_scopes``), which cap
    what the sign-in asks for; a server that lists none gets the plain line.
    Staying connected is asked for where the vendor offers it, which this page
    cannot know, so it is always named. HTML-escaped."""
    entry = connect.server_entry(org.pk, server_id, include_hidden=True) or {}
    requested = _catalog_requested_scopes(entry)
    if requested and connect.OFFLINE_ACCESS not in requested:
        requested = (*requested, connect.OFFLINE_ACCESS)
    lines = _scope_lines(requested, server)
    items = "".join(f"<li>{line}</li>" for line in lines)
    return (
        f'<p class="able">{_org_label(org) or "The app"} will be able to:</p>'
        f'<ul class="able">{items}</ul>'
    )


def _requested_access(org, server_id, server: str) -> str:
    """What the person gives, all true: what the app will be able to do
    (``_able_to``), then two plain points: that this page takes no password,
    with the check to make where they do type one, and that the app can take
    the access away again. The page cannot know who runs the sign-in page, so
    it says nothing about who sees the password there. The app's backend
    revokes an end user's connection (``DELETE /agentcc/end-users/...``).
    HTML-escaped."""
    app = _org_label(org)
    facts = (
        (
            _FACT_LOCK,
            f"{PRODUCT} does not ask for your {server} password. When the "
            "sign-in page opens, check its address before you enter a password.",
        ),
        (_FACT_UNLINK, f"You can disconnect anytime from {app}."),
    )
    items = "".join(f"<li>{icon}<span>{text}</span></li>" for icon, text in facts)
    return _able_to(org, server_id, server) + f'<ul class="facts">{items}</ul>'


def _approve_line(org: str, server: str) -> str:
    """The line before the hand-off: what the vendor's page will ask, by the
    name it shows the app's client (``app_client_name``: the app's own name,
    published via Future AGI; just Future AGI for an app with no name), so
    the person expects it. Both names escaped."""
    shown = f"{org} (via {PRODUCT})" if org else PRODUCT
    return f"<p>Next, {server} will ask you to approve “{shown}”. That is expected.</p>"


REFUSAL_MESSAGE = "This connect link is not valid or has expired."
REFUSAL_CODE = "link_invalid"
_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    # No script runs on these pages, but for the one a page carries with its
    # own nonce (``_page``); the one inline style block is theirs.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
}

_STYLE = (
    ":root{color-scheme:light dark;--bg:#f8f7fc;--card:#fff;--fg:#17151f;"
    "--muted:#5f5a75;--line:#e3dff2;--brand:#6a47f0;--on-brand:#fff;"
    "--note-bg:#fff7e0;--note-fg:#5c4200}"
    "@media (prefers-color-scheme:dark){:root{--bg:#0c0b12;--card:#15131f;"
    "--fg:#f3f1fb;--muted:#b3afc6;--line:#2a2640;--brand:#9a82ff;"
    "--on-brand:#100c24;--note-bg:#2a2210;--note-fg:#f5d98a}}"
    "*{box-sizing:border-box}"
    "body{margin:0;min-height:100vh;display:grid;place-items:center;"
    "align-content:center;gap:16px;"
    "padding:24px 16px;background:var(--bg);color:var(--fg);"
    # Each platform's own UI font by name. Not system-ui: on Linux it can
    # resolve to a font with a single weight, which draws every semibold
    # title and button as regular text.
    "font:16px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,"
    "'Helvetica Neue',Arial,sans-serif}"
    "main{width:100%;max-width:440px;background:var(--card);"
    "border:1px solid var(--line);border-radius:12px;padding:28px 24px}"
    # The title fills the card's width; pretty only keeps a last word from
    # standing alone.
    "h1{font-size:20px;line-height:1.3;margin:0 0 14px;text-wrap:pretty;"
    "font-weight:600}"
    "p{margin:0 0 14px}.muted{color:var(--muted);font-size:14px}"
    "main>:last-child,.actions>:last-child{margin-bottom:0}"
    ".note{background:var(--note-bg);color:var(--note-fg);border-radius:8px;"
    "padding:10px 12px;font-size:14px}"
    "form{margin:18px 0 0}"
    "button,.button{display:block;width:100%;padding:12px 16px;border:0;"
    "border-radius:8px;background:var(--brand);color:var(--on-brand);"
    "font:inherit;font-weight:600;text-align:center;text-decoration:none;"
    "cursor:pointer}"
    ".actions{margin-top:18px}.actions>*+*,form+.button{margin-top:10px}"
    # A retry form after the Return button keeps the same gap as two links.
    ".actions form{margin:0}.actions>*+form{margin-top:10px}"
    # A line after the buttons (the success page's "close this tab").
    ".actions+p{margin-top:14px}"
    ".button.secondary,button.secondary{background:transparent;"
    "color:var(--fg);border:1px solid var(--line)}"
    # Names wrap between words; only a single unbroken run (a long host) may
    # break, and only where it must.
    "main{overflow-wrap:break-word;word-break:normal}"
    # A hyphenated word in a name ("Sign-in") never breaks at its hyphen.
    ".nobr{white-space:nowrap}"
    "code{font:inherit;font-weight:600}"
    "button:focus-visible,.button:focus-visible{outline:3px solid var(--fg);"
    "outline-offset:2px}"
    # The identity row: the app's monogram, a joint, the vendor's mark.
    ".ident{display:flex;align-items:center;gap:12px;margin:0 0 20px;"
    "padding:0 0 16px;border-bottom:1px solid var(--line)}"
    ".marks{display:flex;align-items:center;gap:6px;flex:none}"
    ".mono,.logo,.glyph{width:32px;height:32px;border-radius:8px;flex:none;"
    "display:inline-flex;align-items:center;justify-content:center}"
    ".mono{color:#fff;font-size:13px;font-weight:600;letter-spacing:.02em}"
    ".c0{background:#5b3fd6}.c1{background:#0f766e}.c2{background:#a14a06}"
    ".c3{background:#be185d}.c4{background:#1d4ed8}.c5{background:#15803d}"
    ".logo{background:#fff;border:1px solid var(--line);padding:5px}"
    ".logo svg,.glyph svg{width:100%;height:100%}.logo.dark{display:none}"
    ".glyph{background:var(--line);color:var(--fg);padding:7px}"
    ".joint{display:inline-flex;width:16px;height:16px;color:var(--muted)}"
    ".joint svg{width:100%;height:100%}"
    # Nothing was connected: the joint and the vendor's mark are muted.
    ".ident.off .joint{opacity:.35}"
    ".ident.off .joint~*{filter:grayscale(1);opacity:.5}"
    # Dark: the muted row stays legible against the dark card.
    "@media (prefers-color-scheme:dark){.ident.off .joint{opacity:.7}"
    ".ident.off .joint~*{opacity:.85}}"
    ".ident-name{margin:0;min-width:0;font-size:14px;font-weight:600}"
    # On a narrow card the app takes the first line and the vendor the
    # second, each kept whole (a very long one ends in an ellipsis): never
    # "E2E Echo" on one line and "Sign-in" on the next.
    "@media (max-width:480px){.ident-name{display:flex;flex-direction:column}"
    ".ident-sep{display:none}.ident-app,.ident-vendor{display:block;"
    "white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}"
    # A host never breaks mid-word; a very long one ends in an ellipsis.
    ".nw{white-space:nowrap;display:inline-block;max-width:100%;"
    "overflow:hidden;text-overflow:ellipsis;vertical-align:bottom}"
    # The start page's points, each with its own small mark.
    ".facts{list-style:none;margin:0 0 16px;padding:0;display:grid;gap:10px}"
    ".facts li{display:flex;gap:10px;align-items:flex-start}"
    ".facts svg{flex:none;width:18px;height:18px;margin-top:3px;"
    "color:var(--brand)}"
    # What the app will be able to do: a line, then a short list with muted
    # bullets.
    "p.able{margin:0 0 6px;font-weight:600}"
    "ul.able{margin:0 0 16px;padding:0 0 0 22px}ul.able li+li{margin-top:4px}"
    "ul.able li::marker{color:var(--muted)}"
    # The trust line under the card.
    ".trust{display:flex;flex-wrap:wrap;align-items:center;"
    "justify-content:center;gap:6px;font-size:13px;color:var(--muted)}"
    ".trust a{color:inherit;text-underline-offset:2px}"
    ".trust svg{width:14px;height:14px}"
    # Status marks: a tinted circle, its colour saying the state.
    ".status{width:44px;height:44px;border-radius:50%;display:flex;"
    "align-items:center;justify-content:center;margin:0 0 14px;"
    "background:var(--tint);color:var(--tone)}"
    ".status svg{width:24px;height:24px}"
    ".status.ok{--tint:#e3f6ea;--tone:#137a3b}"
    ".status.error,.status.used{--tint:#fde8e8;--tone:#912018}"
    # The error mark's "!" is drawn heavier than the other marks.
    ".status.error svg{stroke-width:3}"
    ".status.info,.status.wait{--tint:#ece8fd;--tone:#5b3fd6}"
    ".status.neutral,.status.pause{--tint:#eeedf3;--tone:#4d4863}"
    ".status.clock{--tint:#fdf0dc;--tone:#93500a}"
    ".spinner{width:22px;height:22px;border-radius:50%;"
    "border:3px solid currentColor;border-right-color:transparent;"
    "animation:spin .9s linear infinite}"
    "@keyframes spin{to{transform:rotate(1turn)}}"
    "@media (prefers-reduced-motion:reduce){.spinner{animation:none}}"
    "@media (prefers-color-scheme:dark){"
    ".status.ok{--tint:#12301f;--tone:#6fdc9c}"
    ".status.error,.status.used{--tint:#3a1717;--tone:#ffb4ab}"
    ".status.info,.status.wait{--tint:#251f45;--tone:#b7a8ff}"
    ".status.neutral,.status.pause{--tint:#25222f;--tone:#c9c5d8}"
    ".status.clock{--tint:#33240c;--tone:#f5c46b}}"
    # A reference to quote, and its Copy chip: small to look at, with an
    # invisible tap area around it (about 44px). The chip stays hidden until
    # the page's script can copy.
    ".ref code{font:600 13px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,"
    "monospace;color:var(--fg);user-select:all;-webkit-user-select:all}"
    "button.copy{display:inline-flex;align-items:center;justify-content:center;"
    "position:relative;width:auto;min-width:0;min-height:0;margin-left:4px;"
    "padding:3px 10px;border:1px solid var(--line);border-radius:6px;"
    "background:transparent;color:var(--fg);font-size:13px;line-height:1.2;"
    "vertical-align:middle}"
    'button.copy::after{content:"";position:absolute;inset:-8px}'
    "[hidden]{display:none!important}"
    "@media (prefers-color-scheme:dark){.logo{background:var(--card)}"
    ".logo.light{display:none}.logo.dark{display:inline-flex}}"
)


def _wants_html(request) -> bool:
    accept = request.headers.get("Accept", "")
    return "text/html" in accept and "application/json" not in accept


def _vendor(org, server_id) -> tuple[str, dict | None]:
    """What the end user knows the server as, HTML-escaped, and the
    catalog's mark for it (``connect.server_identity``)."""
    identity = connect.server_identity(org.pk, server_id)
    return html.escape(identity.name), identity.icon


def _nw(name: str) -> str:
    """An escaped name with no space in it (a host) as one unbreakable run:
    never "mcp.e2e-" on one line and "public.test" on the next. A name with
    spaces wraps between words, never at a hyphen (``_nobr``)."""
    if re.search(r"\s", name):
        return _nobr(name)
    return f'<span class="nw">{name}</span>'


# Monogram backgrounds; white text on each passes WCAG AA in both themes.
_MONO_COLOURS = 6


def _colour(name: str) -> int:
    """A name's monogram colour, the same on every page."""
    return sum(map(ord, _plain(name))) % _MONO_COLOURS


def _monogram(name: str, colour: int) -> str:
    """Up to two initials of an escaped name in a coloured square, CSS only."""
    plain = _plain(name)
    words = re.findall(r"\w+", plain)
    if not words:
        letters = "?"
    elif len(words) > 1 and re.search(r"\s", plain):
        letters = words[0][0] + words[1][0]
    else:
        letters = words[0][0]
    return (
        f'<span class="mono c{colour}" aria-hidden="true">'
        f"{html.escape(letters.upper())}</span>"
    )


def _logo(icon) -> str:
    """The catalog's mark inline, light and dark, when both are plain shapes
    (``connector_icon``, checked again here because the page inlines it)."""
    if not isinstance(icon, dict):
        return ""
    light, dark = icon.get("light"), icon.get("dark") or icon.get("light")
    if not (connector_icon.valid_svg(light) and connector_icon.valid_svg(dark)):
        return ""
    if light == dark:
        return f'<span class="logo" aria-hidden="true">{light}</span>'
    return (
        f'<span class="logo light" aria-hidden="true">{light}</span>'
        f'<span class="logo dark" aria-hidden="true">{dark}</span>'
    )


# Inline marks: the page fetches nothing (default-src 'none').
_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
    'aria-hidden="true" focusable="false">'
)
_JOINT = (
    f'<span class="joint">{_SVG}<path d="M5 9h12l-3-3"/><path d="M19 15H7l3 3"/>'
    "</svg></span>"
)
_LINK_GLYPH = (
    f'<span class="glyph">{_SVG}<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0'
    '-5.7-5.7l-1 1"/><path d="M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>'
    "</svg></span>"
)


_FACT_LOCK = (
    f'{_SVG}<rect x="5" y="11" width="14" height="9" rx="2"/>'
    '<path d="M8 11V8a4 4 0 0 1 8 0v3"/></svg>'
)
_FACT_UNLINK = (
    f'{_SVG}<path d="M15 4h3a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-3"/>'
    '<path d="M10 17l-5-5 5-5"/><path d="M5 12h11"/></svg>'
)


# The status marks of the pages that end a visit, by state.
_STATUS = {
    "ok": '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    "error": '<path d="M12 7v6"/><path d="M12 17h.01"/>',
    "info": '<path d="M12 11v6"/><path d="M12 7h.01"/>',
    "neutral": '<path d="M7 12h10"/>',
    "clock": '<circle cx="12" cy="12" r="8"/><path d="M12 8v4.5l3 2"/>',
    "pause": '<path d="M9.5 7v10"/><path d="M14.5 7v10"/>',
    # A broken link: two halves of a chain with the bar between them gone.
    "used": (
        '<path d="M9 17H7a5 5 0 0 1 0-10h2"/><path d="M15 7h2a5 5 0 0 1 0 10h-2"/>'
        '<path d="M12 3v2"/><path d="M12 19v2"/>'
    ),
}


def _status(state: str) -> str:
    """The page's status mark: inline SVG in a tinted circle, or "" for none.
    ``wait`` is a CSS-only activity ring (still while motion is reduced)."""
    if state == "wait":
        return (
            '<div class="status wait"><span class="spinner" aria-hidden="true">'
            "</span></div>"
        )
    if state not in _STATUS:
        return ""
    return f'<div class="status {state}">{_SVG}{_STATUS[state]}</svg></div>'


# Who runs these pages, and the product's own policies (the addresses its
# sign-in page links). Links a person follows; nothing is loaded from them.
_TRUST = (
    f'<footer class="trust">{_SVG}<path d="M12 3l7 3v5c0 4.5-3 8.5-7 10'
    '-4-1.5-7-5.5-7-10V6z"/><path d="M9 12l2 2 4-4"/></svg>'
    "<span>Secured by Future AGI</span>"
    '<span aria-hidden="true">·</span>'
    '<a href="https://futureagi.com/privacy" target="_blank" '
    'rel="noopener noreferrer">Privacy</a>'
    '<span aria-hidden="true">·</span>'
    '<a href="https://futureagi.com/terms" target="_blank" '
    'rel="noopener noreferrer">Terms</a></footer>'
)


def _ident(app: str = "", vendor: str = "", icon=None, *, off: bool = False) -> str:
    """The row that says who is asking, for which vendor: ``<app> · <vendor>``
    with the app's monogram and the vendor's mark (else its monogram); on a
    narrow card the app and the vendor take a line each. Both
    names are already escaped. With no app (nothing proves which app sent the
    person) it names none. ``off``: nothing was connected, so the joint and
    the vendor's mark are muted."""
    if not app:
        return (
            f'<div class="ident"><span class="marks">{_LINK_GLYPH}</span>'
            '<p class="ident-name">Account connection</p></div>'
        )
    colour = _colour(app)
    marks = _monogram(app, colour)
    name = app
    if vendor:
        # The vendor's square never takes the app's colour.
        other = _colour(vendor)
        if other == colour:
            other = (other + 1) % _MONO_COLOURS
        marks += _JOINT + (_logo(icon) or _monogram(vendor, other))
        name = (
            f'<span class="ident-app">{app}</span>'
            '<span class="ident-sep"> · </span>'
            f'<span class="ident-vendor">{_nw(vendor)}</span>'
        )
    css = "ident off" if off else "ident"
    return (
        f'<div class="{css}"><span class="marks">{marks}</span>'
        f'<p class="ident-name">{name}</p></div>'
    )


def _org_api_key(request):
    """The org API key that authenticated this request, or None. A bearer
    (browser) session never sets one."""
    key = getattr(request, "org_api_key", None)
    if key is None or getattr(request, "credential_provenance", None):
        return None
    return key


class IsOrgBackendKey(BasePermission):
    """An enabled org API key of type user, held by an Owner or Admin of the
    key's organization."""

    message = "Mint connect links with an organization API key."

    def has_permission(self, request, view):
        key = _org_api_key(request)
        if key is None or key.type not in API_KEY_TYPES or not key.enabled:
            raise PermissionDenied(self.message, code="api_key_required")
        if not may_change_gateway(request.user, key.organization):
            raise PermissionDenied(
                "Only an Owner's or Admin's API key mints connect links.",
                code="not_admin",
            )
        return True


class HostedConnectLinkView(APIView):
    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsOrgBackendKey]
    _gm = GeneralMethods()

    def initial(self, request, *args, **kwargs):
        # Before authentication: with the preview off the route does not exist.
        if not preview_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    @validated_request(
        request_serializer=HostedConnectLinkRequestSerializer,
        responses={
            201: HostedConnectLinkResponseSerializer,
            400: AgentccErrorResponseSerializer,
            403: AgentccErrorResponseSerializer,
            429: AgentccErrorResponseSerializer,
            503: AgentccErrorResponseSerializer,
        },
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request):
        org = _org_api_key(request).organization
        data = request.validated_data
        try:
            minted = hosted_connect.mint(
                org,
                data["external_user_id"],
                data["server_id"],
                data["return_url"],
                data.get("success_redirect_uri"),
            )
        except hosted_connect.MintRefused as refused:
            response = self._gm.custom_error_response(
                refused.status, str(refused), code=refused.code
            )
            if refused.retry_after is not None:
                response["Retry-After"] = str(refused.retry_after)
            return response
        response = self._gm.success_response(
            {
                "url": minted.url,
                "expires_at": minted.expires_at.isoformat(),  # type: ignore[attr-defined]
                "link_id": minted.link_id,
            },
            status=201,
        )
        response["Cache-Control"] = "no-store"
        return response


class HostedConnectConfirmView(APIView):
    """The organization's backend confirms an opened link for the end user it
    signed in. Without this a forwarded link cannot complete a connection."""

    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsOrgBackendKey]
    _gm = GeneralMethods()

    def initial(self, request, *args, **kwargs):
        if not preview_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    @validated_request(
        request_serializer=HostedConnectConfirmRequestSerializer,
        responses={
            200: HostedConnectConfirmResponseSerializer,
            403: AgentccErrorResponseSerializer,
            404: AgentccErrorResponseSerializer,
        },
        request_methods=["POST"],
        reject_unknown_fields=True,
    )
    def post(self, request, link_id):
        org = _org_api_key(request).organization
        try:
            hosted_connect.confirm(
                org,
                link_id,
                request.validated_data["external_user_id"],
                request.validated_data["connect_proof"],
            )
        except hosted_connect.ConfirmRefused:
            return self._gm.not_found("No open connect link matches.")
        response = self._gm.success_response({"confirmed": True})
        response["Cache-Control"] = "no-store"
        return response


class HostedConnectSettingsView(APIView):
    """``GET`` reads and ``PUT`` replaces the origins a link's ``return_url``
    may name and the app's profile (website, logo, terms and privacy pages)
    its client shows a vendor. A ``PUT`` with no ``app`` keeps the stored
    profile; ``GET`` says whether there is a logo, never echoes it. An
    Owner's or Admin's org API key only, like the mint."""

    authentication_classes = [APIKeyAuthentication]
    permission_classes = [IsOrgBackendKey]
    _gm = GeneralMethods()

    def initial(self, request, *args, **kwargs):
        if not preview_enabled():
            raise NotFound()
        super().initial(request, *args, **kwargs)

    def _answer(self, org):
        response = self._gm.success_response(
            {
                "return_origins": hosted_connect.return_origins(org),
                "app": hosted_connect.app_profile_shown(
                    hosted_connect.app_profile(org)
                ),
            }
        )
        response["Cache-Control"] = "no-store"
        return response

    @validated_request(
        responses={
            200: HostedConnectSettingsResponseSerializer,
            403: AgentccErrorResponseSerializer,
        },
    )
    def get(self, request):
        return self._answer(_org_api_key(request).organization)

    @validated_request(
        request_serializer=HostedConnectSettingsSerializer,
        responses={
            200: HostedConnectSettingsResponseSerializer,
            400: AgentccErrorResponseSerializer,
            403: AgentccErrorResponseSerializer,
        },
        request_methods=["PUT"],
        reject_unknown_fields=True,
    )
    def put(self, request):
        org = _org_api_key(request).organization
        data = request.validated_data
        try:
            hosted_connect.set_hosted_settings(
                org,
                data["return_origins"],
                data["app"] if "app" in data else hosted_connect.KEEP,
            )
        except hosted_connect.AppProfileInvalid as refused:
            return self._gm.custom_error_response(400, str(refused), code=refused.code)
        except ValueError as refused:
            return self._gm.custom_error_response(
                400, str(refused), code="return_origin_invalid"
            )
        return self._answer(org)


def _return_url(link) -> str:
    """Where this link's app wants its person back
    (``hosted_connect.app_return_url``); never carries the proof."""
    return hosted_connect.app_return_url(link)


def _button(href: str, label: str, *, secondary: bool = False) -> str:
    css = "button secondary" if secondary else "button primary"
    return f'<a class="{css}" href="{html.escape(href, quote=True)}">{label}</a>'


def _end_page(
    heading: str,
    message: str,
    *,
    app: str = "",
    return_to: str = "",
    action: str = "",
    action_label: str = "Try again",
    return_label: str = "",
    closing: bool = True,
    status: int = 200,
    ident: str = "",
    state: str = "",
    after: str = "",
    action_secondary: bool = False,
    script: str = "",
) -> HttpResponse:
    """The shared card for every page that ends a visit: one plain cause, then
    what to do next. ``app`` is the already-escaped name of the asking app;
    ``return_to`` adds a Return button, ``action`` a form posting back here
    for a retry, labelled ``action_label``; ``return_label`` replaces the
    default Return text. ``state`` names its status mark (``_status``).
    ``after`` follows the buttons. ``action_secondary``: the Return button
    leads and the retry follows it as the secondary button. ``script`` is the
    page's one script (``_page``)."""
    where = return_label or (f"Return to {app}" if app else "Return to the app")
    secondary = action_secondary and bool(return_to)
    form = (
        (
            f'<form method="post" action="{action}">'
            f'<button type="submit" class="{"secondary" if secondary else "primary"}">'
            f"{action_label}</button></form>"
        )
        if action
        else ""
    )
    if secondary:
        buttons = _button(return_to, where) + form
    else:
        buttons = form
        if return_to:
            buttons += _button(return_to, where, secondary=bool(action))
    if not buttons:
        buttons_html = (
            '<p class="muted">You can close this page.</p>' if closing else ""
        )
    else:
        buttons_html = f'<div class="actions">{buttons}</div>'
    page = _page(
        heading,
        message + buttons_html + after,
        ident=ident,
        mark=_status(state),
        script=script,
    )
    page.status_code = status
    return page


def _refused(request=None, error: "hosted_connect.LinkInvalid | None" = None):
    """The one refusal. A browser gets a page with the same words; any other
    caller gets the JSON envelope. Same status and headers either way. A
    browser that holds the link itself is told when it expired and when it
    was already used (``error.reason``), and for a used link whether its end
    user is connected now and since when (``_connected_since``), else the
    link's reference to quote; nothing more."""
    if request is not None and _wants_html(request):
        reason = getattr(error, "reason", "invalid")
        link = getattr(error, "link", None)
        if link is not None and reason in ("expired", "used"):
            app = _org_label(link.organization)
            vendor, icon = _vendor(link.organization, link.server_id)
            server = _nw(vendor)
            since = _connected_since(link) if reason == "used" else None
            after = script = ""
            if since is not None:
                # One definite state, from what the server holds: this end
                # user's account there is connected, and since when.
                heading = "You're already connected"
                body = (
                    f"<p>Your {server} account is connected to {app}. This link "
                    "was already used, so there's nothing more to do.</p>"
                    f'<p class="muted">Connected since {_day(since)}.</p>'
                )
                state = "ok"
            elif reason == "used":
                heading = "This link was already used"
                body = (
                    f"<p>Your {server} account isn't connected yet. Sign-in links "
                    f"work only once, so go back to {app} to get a new link.</p>"
                )
                state = "used"
                after, script = _reference(link, app)
            else:
                heading = "This link has expired"
                body = (
                    "<p>Nothing was connected. For your security, sign-in links "
                    f"expire after a few minutes. Go back to {app} to get a new "
                    "one.</p>"
                )
                state = "clock"
            return _end_page(
                heading,
                body,
                app=app,
                return_to=_return_url(link),
                status=403,
                ident=_ident(app, vendor, icon),
                state=state,
                after=after,
                script=script,
            )
        response = _page(
            "This link does not work",
            f"<p>{html.escape(REFUSAL_MESSAGE)}</p>"
            '<p class="muted">Go back to the app that sent you here and start '
            "again to get a new link.</p>",
            mark=_status("error"),
        )
        response.status_code = 403
        return response
    response = JsonResponse(
        build_error_envelope(REFUSAL_MESSAGE, status_code=403, code=REFUSAL_CODE),
        status=403,
    )
    for name, value in _PAGE_HEADERS.items():
        response[name] = value
    return response


def _connected_since(link):
    """When the link's end user's active connection to the link's server was
    made, or None when they hold none now. Read only; any failure answers
    not connected."""
    try:
        return (
            Credential.objects.filter(
                organization_id=link.organization_id,
                server_id=link.server_id,
                scope=Credential.Scope.END_USER,
                end_user_id=link.end_user_id,
                status=Credential.Status.ACTIVE,
            )
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
    except Exception:  # noqa: BLE001 - a wording choice must never fail the page
        return None


def _day(moment) -> str:
    """A date as people write it: "November 25, 2026" (UTC)."""
    return f"{moment:%B} {moment.day}, {moment.year}"


def _reference_id(link) -> str:
    """The reference a person can quote for a link: "HC-" and the first eight
    hex digits of its id, upper-cased (the same one the app's own pages
    show)."""
    digits = re.sub(r"[^0-9a-fA-F]", "", str(link.pk))[:8]
    return "HC-" + digits.upper().ljust(8, "0")


# Copies the reference; the Copy chip is shown only once this has run.
_COPY_SCRIPT = (
    'var b=document.querySelector("button.copy"),r=document.getElementById("ref");'
    "if(b&&r&&navigator.clipboard){b.hidden=false;"
    'b.addEventListener("click",function(){'
    "navigator.clipboard.writeText(r.textContent).then("
    'function(){b.textContent="Copied"},function(){})})}'
)


# Shows the Close button and hides the line it replaces; a tab the script
# did not open may refuse to close, so after a moment the button gives way
# to a line saying the tab can be closed.
_CLOSE_SCRIPT = (
    'var b=document.getElementById("close"),'
    'h=document.getElementById("close-hint");'
    "if(b){b.hidden=false;if(h)h.hidden=true;"
    'b.addEventListener("click",function(){window.close();'
    "setTimeout(function(){if(!b.parentNode)return;"
    'var p=document.createElement("p");p.className="muted";'
    'p.textContent="You can close this tab now.";'
    "b.parentNode.replaceChild(p,b)},300)})}"
)


def _reference(link, app: str) -> tuple[str, str]:
    """The line with the link's reference, saying what it is for (quoting it
    to ``app``, already escaped), and its Copy chip, and the script that
    copies it. Without script the reference is still there to select."""
    line = (
        f'<p class="muted ref">If you contact {app} for help, quote this '
        "reference ID: "
        f'<code id="ref">{html.escape(_reference_id(link))}</code> '
        '<button type="button" class="copy" aria-label="Copy reference ID" '
        "hidden>Copy</button></p>"
    )
    return line, _COPY_SCRIPT


def _not_available(request, org_id=None, sealed="") -> HttpResponse:
    """Preview off: the route does not exist. A browser is told so in words,
    and by the app's name only when it holds a link that proves which app."""
    if not _wants_html(request):
        response = HttpResponse()
        for name, value in _PAGE_HEADERS.items():
            response[name] = value
        response.status_code = 404
        return response
    app, link, ident, server = "", None, "", ""
    if org_id and sealed:
        try:
            link = hosted_connect.check_link(org_id, sealed)
        except hosted_connect.LinkInvalid as error:
            link = error.link
        except Exception:  # noqa: BLE001 - a naming nicety must never fail the page
            link = None
        if link is not None:
            app = _org_label(link.organization)
            vendor, icon = _vendor(link.organization, link.server_id)
            server = _nw(vendor)
            ident = _ident(app, vendor, icon)
    unchanged = "is paused for now. Nothing was connected, and nothing was changed."
    if not app:
        # Nothing proves which app sent the person: no app is named, and
        # there is no address to send them back to. A Close button, shown
        # only once the page's script can try to close it; without script
        # the line under it says closing the page is enough.
        return _end_page(
            "Account connections are paused",
            f"<p>Connecting accounts here {unchanged}</p>"
            f'<p class="muted">{PRODUCT} runs this sign-in page for the app you '
            "came from. Go back to that app and try again later.</p>",
            closing=False,
            status=404,
            state="pause",
            after='<div class="actions"><button type="button" class="primary" '
            'id="close" hidden>Close this page</button></div>'
            '<p class="muted" id="close-hint">You can close this page.</p>',
            script=_CLOSE_SCRIPT,
        )
    return _end_page(
        f"{app} has paused account connections",
        f"<p>Connecting your {server} account to {app} {unchanged}</p>"
        f'<p class="muted">Try again later from {app}.</p>',
        app=app,
        return_to=_return_url(link),
        status=404,
        ident=ident,
        state="pause",
    )


def _page(
    heading: str,
    body: str,
    *,
    head: str = "",
    ident: str = "",
    mark: str = "",
    script: str = "",
) -> HttpResponse:
    """One hosted page: titled, readable at 375px, light and dark. ``ident``
    is its ``_ident`` row (without one the page names no app); ``mark`` its
    status mark, above the heading. ``script`` is the page's one script: it
    runs under a nonce made for this response, and nothing else does."""
    title = re.sub(r"<[^>]+>", "", heading)
    nonce = secrets.token_urlsafe(18) if script else ""
    tail = f'<script nonce="{nonce}">{script}</script>' if script else ""
    response = HttpResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"{head}<title>{title}</title><style>{_STYLE}</style></head>"
        f"<body><main>{ident or _ident()}{mark}<h1>{heading}</h1>{body}</main>"
        f"{_TRUST}{tail}</body></html>",
        status=200,
        content_type="text/html; charset=utf-8",
    )
    for name, value in _PAGE_HEADERS.items():
        response[name] = value
    if nonce:
        response["Content-Security-Policy"] = (
            f"default-src 'none'; style-src 'unsafe-inline'; "
            f"script-src 'nonce-{nonce}'; frame-ancestors 'none'"
        )
    return response


def _start_label(server: str) -> str:
    """The start page's button: where it goes next. "Continue to <vendor>
    sign-in", unless the vendor's name already says sign-in."""
    if re.search(r"sign[- ]?in$", _plain(server), re.IGNORECASE):
        return f"Continue to {server}"
    return f"Continue to {server} sign-in"


# The sealed single-use link is this form's capability and its CSRF token:
# the page has no session to forge a request with.
@csrf_exempt
@require_http_methods(["GET", "POST"])
def hosted_connect_start(request, org_id):
    """GET checks the link and shows a Continue button, writing nothing, so a
    link scanner or prefetch cannot use it up. POST (the person's click)
    consumes the link and binds it to this browser's cookie. Slice 2
    continues from the POST into the upstream sign-in."""
    sealed = (request.GET if request.method == "GET" else request.POST).get(
        hosted_connect.LINK_PARAM, ""
    )
    if not preview_enabled():
        return _not_available(request, org_id, sealed)
    if request.method == "GET":
        try:
            row = hosted_connect.check_link(org_id, sealed)
        except hosted_connect.LinkInvalid as error:
            return _refused(request, error)
        vendor, icon = _vendor(row.organization, row.server_id)
        org = _org_label(row.organization)
        server = _nw(vendor)
        back = _return_url(row)
        # Cancel leaves for the app; with nowhere registered to send the
        # person, the page says closing it is enough.
        cancel = (
            _button(back, "Cancel", secondary=True)
            if back
            else '<p class="muted">To stop, close this page. Nothing is '
            "connected until you continue.</p>"
        )
        return _page(
            _headline(org, server),
            _requested_access(row.organization, row.server_id, server)
            + _forwarding_warning(org)
            # No query in the action: the POST must not repeat ?link= in logs.
            + f'<form method="post" action="{html.escape(request.path, quote=True)}">'
            f'<input type="hidden" name="{hosted_connect.LINK_PARAM}" '
            f'value="{html.escape(sealed, quote=True)}">'
            f'<button type="submit" class="primary">{_start_label(server)}</button>'
            "</form>" + (f'<div class="actions">{cancel}</div>' if back else cancel),
            ident=_ident(org, vendor, icon),
        )
    try:
        opened = hosted_connect.open_link(org_id, sealed)
    except hosted_connect.LinkInvalid as error:
        return _refused(request, error)
    # The proof goes to this browser only, in the fragment: a fragment is never
    # sent in a request, so no server log or Referer holds it. 303, so the
    # POST is not repeated at the developer's page.
    response = HttpResponseRedirect(opened.return_to, status=303)
    for name, value in _PAGE_HEADERS.items():
        response[name] = value
    response.set_cookie(
        opened.cookie_name,
        opened.cookie_value,
        max_age=opened.max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="Lax",
    )
    return response


def _waiting(org: str, ident: str, path: str, back: str, tries: int) -> HttpResponse:
    """The unconfirmed continue page after ``tries`` looks. While the backoff
    lasts it waits and looks again by itself (a meta refresh: no script runs
    here), with a way back to the app meanwhile; once it has waited about
    ``SLOW_AFTER`` seconds it says it is still waiting and leads with the way
    back, keeping on looking. After
    the last look it says so and offers a way back and a way to try again.
    A GET writes nothing either way."""
    action = html.escape(path, quote=True)
    if tries < len(WAIT_DELAYS):
        following = f"{path}?n={tries + 1}"
        head = (
            f'<meta http-equiv="refresh" content="{WAIT_DELAYS[tries]};'
            f'url={action}?n={tries + 1}">'
        )
        if sum(WAIT_DELAYS[:tries]) >= SLOW_AFTER:
            # Taking longer than usual: going back to the app leads, and
            # waiting on is the second choice. Still looking by itself. With
            # no way back, Keep waiting is the one action, so it is primary.
            stay = (
                "You can wait here or go back"
                if back
                else "You can wait here, or close this page"
            )
            buttons = (_button(back, f"Return to {org}") if back else "") + _button(
                following, "Keep waiting", secondary=bool(back)
            )
            return _page(
                f"Still waiting for {org}",
                f'<p role="status">{org} hasn\'t confirmed yet. {stay}; nothing '
                "has been connected.</p>"
                '<p class="muted">This page keeps checking by itself.</p>'
                + _FORWARDED_LINK_LINE
                + f'<div class="actions">{buttons}</div>',
                head=head,
                ident=ident,
                mark=_status("wait"),
            )
        leave = _button(back, f"Return to {org}", secondary=True) if back else ""
        return _page(
            f"Waiting for {org} to finish connecting…",
            "<p>This usually takes a few seconds. This page checks automatically "
            "and moves on by itself.</p>"
            + _FORWARDED_LINK_LINE
            + '<div class="actions">'
            + _button(following, "Check again", secondary=True)
            + f"{leave}</div>",
            head=head,
            ident=ident,
            mark=_status("wait"),
        )
    # Stopped looking: no refresh. Try again starts the wait over.
    buttons = (_button(back, f"Return to {org}") if back else "") + _button(
        path, "Try again", secondary=bool(back)
    )
    return _page(
        f"{org} didn't finish connecting",
        f"<p>{org} didn't confirm this connection, so nothing was connected. Go "
        f"back to {org} and start again, or try again here.</p>"
        + _FORWARDED_LINK_LINE
        + f'<div class="actions">{buttons}</div>',
        ident=ident,
        mark=_status("error"),
    )


_CONTINUE_REASONS = {
    "not_found": "This account cannot be connected here.",
    "server_not_found": "This account cannot be connected here.",
    "sign_in_not_served": "This account cannot be connected here.",
    "app_registration_off": "This account cannot be connected here yet.",
    "another_vendors_sign_in": "This account cannot be connected here.",
}


def _continue_approval(link, org: str, server: str, *, after_waiting: bool) -> str:
    try:
        app_client = connect.end_user_uses_app_client(link.organization, link.server_id)
    except connect.ConnectRefused:
        # No consent name to promise. Leave sign-in errors to the button's POST.
        return ""
    if app_client:
        return _approve_line(org, server)
    verb = "will now ask" if after_waiting else "will ask"
    return (
        f"<p>{server} {verb} you to approve {PRODUCT}, which connects your "
        f"account for {org}. That's expected.</p>"
    )


@csrf_exempt
@require_http_methods(["GET", "POST"])
def hosted_connect_continue(request, org_id, link_id):
    """The opened link's browser goes on to the upstream sign-in, but only
    once the organization's backend has confirmed the connection for its
    signed-in user. Until then this answers a page that waits, starting
    nothing. The cookie the open set is the only capability: another browser,
    another org's id, a spent or expired link all get the one refusal."""
    if not preview_enabled():
        return _not_available(request)
    try:
        link = hosted_connect.continue_link(org_id, link_id, request.COOKIES)
    except hosted_connect.LinkInvalid as error:
        return _refused(request, error)
    org = _org_label(link.organization)
    vendor, icon = _vendor(link.organization, link.server_id)
    server = _nw(vendor)
    ident = _ident(org, vendor, icon)
    action = html.escape(request.path, quote=True)
    back = _return_url(link)
    if request.method == "GET":
        if link.confirmed_at is None:
            # Not confirmed yet: look again on our own, backing off, before
            # asking the person to do anything. A GET writes nothing.
            try:
                tries = max(0, min(int(request.GET.get("n", "0")), len(WAIT_DELAYS)))
            except ValueError:
                tries = 0
            return _waiting(org, ident, request.path, back, tries)
        # A click, not an automatic step: a page that starts a sign-in on its
        # own could be started by anything that loads it.
        cancel = (
            f'<div class="actions">{_button(back, "Cancel", secondary=True)}</div>'
            if back
            else '<p class="muted">To stop, close this page.</p>'
        )
        after_waiting = "n" in request.GET
        able = _able_to(link.organization, link.server_id, server)
        then = (
            _continue_approval(link, org, server, after_waiting=after_waiting)
            + f'<p class="muted">Then you\'ll return to {org}. You can disconnect '
            f"anytime from {org}.</p>"
            f'<form method="post" action="{action}">'
            f'<button type="submit" class="primary">Continue to {server}</button>'
            "</form>" + cancel
        )
        if after_waiting:
            # Came here from the waiting page: say the wait is over, and
            # still ask for the click.
            return _page(
                f"{org} confirmed: continuing to {server}",
                able + then,
                ident=ident,
                mark=_status("ok"),
            )
        return _page(
            _headline(org, server),
            able + then,
            ident=ident,
        )
    if link.confirmed_at is None:
        # A stale page's button: back to the waiting page, from the start.
        response = HttpResponseRedirect(request.path, status=303)
        for name, value in _PAGE_HEADERS.items():
            response[name] = value
        return response
    try:
        started = connect.start_end_user(link.organization, link)
    except connect.ConnectRefused as refused:
        text = _CONTINUE_REASONS.get(refused.code, "The sign-in could not start.")
        return _end_page(
            "Not connected",
            f"<p>{html.escape(text)}</p>"
            f'<p class="muted">Go back to {org} and start again.</p>',
            app=org,
            return_to=back,
            status=refused.status,
            ident=ident,
            state="error",
        )
    response = HttpResponseRedirect(started.authorize_url)
    for name, value in _PAGE_HEADERS.items():
        response[name] = value
    response.set_cookie(
        started.cookie_name,
        started.cookie_value,
        max_age=started.max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="Lax",
    )
    return response
