"""An attached picture in a form that every route of the chat takes."""

from __future__ import annotations

import base64
import io

from ee.falcon_ai.llm_client import image_type

# PNG, JPEG and WebP are taken by all providers of the chat. Google and xAI do not list
# GIF, and one picture that a provider refuses ends the whole message.
_TAKEN_BY_ALL = frozenset({"image/png", "image/jpeg", "image/webp"})
# A GIF of a few KB can be drawn on a canvas that takes gigabytes.
_MAX_GIF_PIXELS = 25_000_000


def sendable_picture(data: str) -> tuple[str, str] | None:
    """Type and base64 text to send for the picture in ``data``, or None.

    A GIF becomes a PNG of its first frame. None: it is no picture that can be shown,
    or a damaged GIF. PNG, JPEG and WebP are known by their first bytes only, so a
    damaged one is sent as it is.
    """
    kind = image_type("", data)
    if kind in _TAKEN_BY_ALL:
        return kind, data
    if kind != "image/gif":
        return None
    from PIL import Image

    try:
        raw = io.BytesIO(base64.b64decode(data))
        with Image.open(raw, formats=("GIF",)) as picture:
            if picture.width * picture.height > _MAX_GIF_PIXELS:
                return None
            png = io.BytesIO()
            picture.save(png, "PNG")
    except Exception:  # noqa: BLE001 - Pillow raises many kinds for a damaged file
        return None
    return "image/png", base64.b64encode(png.getvalue()).decode("ascii")
