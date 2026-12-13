"""What a vendor reads about an organization's own app's client (hosted
connect), on the host that serves the callback:

- ``GET /connect/clients/{signed}.json`` is the app's client metadata
  document (CIMD): the client id is this URL, and the document names the app
  (its name alone), its mark, its return origin, the hosted callback and a
  software statement naming Future AGI as the publisher
  (``mcp_upstream_oauth.app_client_document``).
- ``GET /connect/app-mark/{signed}.svg`` is the app's mark, the ``logo_uri``
  its client is registered with when it has no logo: its monogram (the
  initials and colour the hosted pages show) as a standalone SVG with no
  script and nothing fetched.
- ``GET /connect/app-logo/{signed}.png`` is the app's own logo, the PNG its
  backend set in the hosted connect settings, and then its ``logo_uri``. The
  URL names a digest of the logo, so a changed or removed logo's old URL
  answers 404.

All three URLs are signed (``django.core.signing``), so they name only an
organization we made them for; any other answers 404. Neither reads a
credential or a cookie.
"""

import html
import re

from django.http import HttpResponse, HttpResponseNotFound, JsonResponse
from django.views.decorators.http import require_GET

from agentcc.services import mcp_upstream_oauth as connect

# The hosted pages' monogram backgrounds (white text on each passes WCAG AA).
MONO_COLOURS = ("#5b3fd6", "#0f766e", "#a14a06", "#be185d", "#1d4ed8", "#15803d")
_MARK_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "public, max-age=3600",
}
_LOGO_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "public, max-age=3600",
}


def initials(name: str) -> str:
    """Up to two initials of a plain name, as the hosted pages' monogram
    shows them: the first letters of its first two words when it has a
    space, else of its first word; ``?`` for none."""
    plain = name.strip()
    words = re.findall(r"\w+", plain)
    if not words:
        return "?"
    if len(words) > 1 and re.search(r"\s", plain):
        return (words[0][0] + words[1][0]).upper()  # type: ignore[no-any-return]
    return words[0][0].upper()  # type: ignore[no-any-return]


def colour(name: str) -> str:
    """A plain name's monogram colour, the one the hosted pages give it."""
    return MONO_COLOURS[sum(map(ord, name.strip())) % len(MONO_COLOURS)]


def monogram_svg(name: str) -> str:
    """The app's monogram as a standalone SVG: a rounded square in its
    colour with its initials in white. Shapes and text only."""
    letters = html.escape(initials(name))
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="96" height="96" '
        'viewBox="0 0 96 96">'
        f'<rect width="96" height="96" rx="24" fill="{colour(name)}"/>'
        '<text x="48" y="48" dy=".35em" text-anchor="middle" fill="#fff" '
        'font-family="Inter,system-ui,-apple-system,Segoe UI,Helvetica,Arial,'
        'sans-serif" font-size="38" font-weight="600">'
        f"{letters}</text></svg>"
    )


def _not_found():
    response = HttpResponseNotFound()
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def app_mark(request, signed):
    """The app's mark, for a vendor's consent page."""
    org = connect.app_mark_org(signed)
    if org is None:
        return _not_found()
    # The name exactly as the hosted pages take it, so the colour is theirs.
    response = HttpResponse(
        monogram_svg(org.display_name or org.name or ""),
        content_type="image/svg+xml",
    )
    for name, value in _MARK_HEADERS.items():
        response[name] = value
    return response


@require_GET
def app_logo(request, signed):
    """The app's own logo, for a vendor's consent page."""
    raw = connect.app_logo(signed)
    if raw is None:
        return _not_found()
    response = HttpResponse(raw, content_type="image/png")
    for name, value in _LOGO_HEADERS.items():
        response[name] = value
    return response


@require_GET
def app_client_document(request, signed):
    """The app's client metadata document: the client id is this URL."""
    document = connect.app_client_document(signed)
    if document is None:
        return _not_found()
    response = JsonResponse(document)
    response["Cache-Control"] = "public, max-age=300"
    response["X-Content-Type-Options"] = "nosniff"
    return response
