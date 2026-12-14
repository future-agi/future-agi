"""Parse a shared post link on X. The link is never fetched."""

from __future__ import annotations

import re

# Strict: https, x.com or twitter.com (lowercase), a 1-15 char handle, a numeric id,
# an optional trailing slash and query. The frontend regex is a literal copy.
_POST_RE = re.compile(
    r"https://(?P<host>x\.com|twitter\.com)/(?P<handle>[A-Za-z0-9_]{1,15})"
    r"/status/(?P<id>[0-9]{1,20})/?(?:\?[^\s#]*)?"
)


def parse_post_link(raw: str) -> tuple[str, str] | None:
    """``(canonical_url, status_id)``, or None when the link is not a post on X."""
    match = _POST_RE.fullmatch(raw.strip())
    if not match:
        return None
    status_id = str(int(match["id"]))  # leading zeros are the same post
    if status_id == "0":
        return None
    return f"https://x.com/{match['handle'].lower()}/status/{status_id}", status_id
