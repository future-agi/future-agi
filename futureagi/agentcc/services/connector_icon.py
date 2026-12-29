"""The catalog's app marks: inline SVG that is only plain shapes.

The embed's CSP allows no data: URI and no external image, so the Console
renders a mark as an element. That makes the markup trusted input to a page,
so the loader refuses anything that is not one ``<svg>`` root with a viewBox
and the SVG namespace, only shapes and groups, only presentational attributes
whose values hold no URL, scheme, style or reference, no text, comment,
processing instruction, DOCTYPE, entity or CDATA, ASCII on one line, at most
8 KB. The manifest loader (agentcc-gateway, manifest/svg.go) applies the same
rules at build time; this is the second check, at load.
"""

import re
import xml.etree.ElementTree as ET  # noqa: S405 - entities and DOCTYPE are refused first

SVG_NS = "http://www.w3.org/2000/svg"
MAX_CHARS = 8192
ELEMENTS = frozenset(
    {"svg", "g", "path", "circle", "rect", "ellipse", "line", "polyline", "polygon"}
)
ATTRIBUTES = frozenset(
    {
        "d", "fill", "fill-rule", "clip-rule", "opacity", "fill-opacity",
        "transform", "cx", "cy", "r", "rx", "ry", "x", "y", "x1", "y1", "x2",
        "y2", "width", "height", "points", "viewBox", "stroke", "stroke-width",
        "stroke-linecap", "stroke-linejoin", "stroke-miterlimit",
        "stroke-opacity", "stroke-dasharray", "stroke-dashoffset",
    }
)  # fmt: skip
_VALUE = re.compile(r"[A-Za-z0-9 .,#()%+-]*")
_PRINTABLE = re.compile(r"[\x20-\x7e]*")


def valid_svg(markup) -> bool:
    """Whether ``markup`` is a plain mark. Never raises."""
    if not isinstance(markup, str) or not markup or len(markup) > MAX_CHARS:
        return False
    if not markup.startswith("<svg ") or not markup.endswith("</svg>"):
        return False
    if _PRINTABLE.fullmatch(markup) is None:
        return False
    lowered = markup.lower()
    if (
        "&" in markup
        or "<!" in markup
        or "<?" in markup
        or "url(" in lowered
        or "javascript" in lowered
    ):
        return False
    # xmlns may appear once, on the root: the parser consumes it, so count it here.
    if lowered.count("xmlns") != 1 or markup.index("xmlns") > markup.index(">"):
        return False
    try:
        root = ET.fromstring(markup)  # noqa: S314 - see the import
    except ET.ParseError:
        return False
    if root.tag != f"{{{SVG_NS}}}svg" or "viewBox" not in root.attrib:
        return False
    return _plain(root, depth=0)


def _plain(node, depth: int) -> bool:
    namespace, _, name = node.tag.rpartition("}")
    if namespace != "{" + SVG_NS or name not in ELEMENTS:
        return False
    if (name == "svg") != (depth == 0):
        return False
    if (node.text or "").strip() or (node.tail or "").strip():
        return False
    for key, value in node.attrib.items():
        if key not in ATTRIBUTES or _VALUE.fullmatch(value) is None:
            return False
    return all(_plain(child, depth + 1) for child in node)
