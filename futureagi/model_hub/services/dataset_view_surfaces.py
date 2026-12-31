"""Keep grid views and row layouts apart in the one saved view table."""

import hashlib
import json
import re

from django.db.models import Q
from rest_framework.exceptions import ValidationError

from model_hub.models.dataset_views import DatasetSavedView
from model_hub.services.dataset_row_state import (
    ARCHIVED,
    MAX_TAG_LENGTH,
    ROW_STATUSES,
)
from model_hub.services.dataset_view_state import validate_grid_state

GRID = "grid"
ROW_LAYOUT = "rowLayout"
SURFACES = (GRID, ROW_LAYOUT)

# The table has no surface column. A row layout is stored with this key in its
# state; a grid state cannot hold it (STATE_KEYS), so a row without it is a grid.
SURFACE_KEY = "surface"
# Names are unique per dataset and author in the table. The prefix lets a layout
# and a grid view share a name, since neither list shows the other.
LAYOUT_NAME_PREFIX = f"{ROW_LAYOUT}:"
STORED_NAME_LENGTH = 120

RENDERER_HTML_BYTES = 64 * 1024
# A layout holds one renderer and an entry per column.
STATE_BYTES = {GRID: 64 * 1024, ROW_LAYOUT: 256 * 1024}

LAYOUT_KEYS = {"v", "row_kind", "columns", "fields", "controls", "renderer"}
ROW_KINDS = ("row", "conversation", "task")
FIELD_KEYS = {
    "column_id",
    "column_name",
    "view",
    "side",
    "hidden",
    "label",
    "collapsed",
}
LABEL_LENGTH = 200
TEXT_LENGTH = 2000
CONTROL_KEYS = {
    "set_field": {"column_id", "value"},
    "set_status": {"status", "reason"},
    "add_tag": {"tag"},
}
# jsonb refuses these characters.
_UNSTORABLE = re.compile("[\\x00\\ud800-\\udfff]")


def _require(condition, message):
    if not condition:
        raise ValidationError({"state": message})


def surface_filter(surface):
    """The saved views of one surface."""
    if surface == GRID:
        return Q(**{f"state__{SURFACE_KEY}__isnull": True})
    return Q(**{f"state__{SURFACE_KEY}": surface})


def view_surface(view):
    state = view.state if isinstance(view.state, dict) else {}
    return state.get(SURFACE_KEY, GRID)


def shown_view(view):
    """A stored view's surface, name and state as its page saved them."""
    surface = view_surface(view)
    if surface == GRID:
        return {"surface": surface, "name": view.name, "state": view.state}
    return {
        "surface": surface,
        "name": view.name.removeprefix(LAYOUT_NAME_PREFIX),
        "state": {k: v for k, v in view.state.items() if k != SURFACE_KEY},
    }


def stored_view(surface, name, state, dataset):
    """The checked name and state to store for a view of ``surface``."""
    if surface == GRID:
        return {"name": name, "state": validate_grid_state(state, dataset)}
    stored_name = f"{LAYOUT_NAME_PREFIX}{name}"
    if len(stored_name) > STORED_NAME_LENGTH:
        limit = STORED_NAME_LENGTH - len(LAYOUT_NAME_PREFIX)
        raise ValidationError(
            {"name": f"A layout name has at most {limit} characters."}
        )
    return {
        "name": stored_name,
        "state": {SURFACE_KEY: ROW_LAYOUT, **validate_row_layout_state(state)},
    }


def check_restorable(view, dataset):
    """Refuse a deleted view that no longer fits its dataset.

    A grid view filters and sorts on its columns, so they must still exist. The
    Row tab names a layout's missing columns and skips them.
    """
    if view_surface(view) == GRID:
        validate_grid_state(view.state, dataset)


def saved_views(surface=None):
    views = DatasetSavedView.objects.all()
    return views if surface is None else views.filter(surface_filter(surface))


def check_state_size(surface, state):
    """Bound a state and refuse text the database cannot store."""
    limit = STATE_BYTES[surface]
    _require(isinstance(state, dict), "View state must be an object.")
    pending = [state]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            pending.extend(item)
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif isinstance(item, str):
            _require(
                not _UNSTORABLE.search(item),
                "View state has characters that cannot be stored.",
            )
    size = len(json.dumps(state, ensure_ascii=False).encode())
    _require(
        size <= limit, f"View state must be an object of at most {limit // 1024} KiB."
    )


def _is_text(value, limit, *, blank=False):
    return isinstance(value, str) and len(value) <= limit and (blank or value.strip())


def _check_field(field):
    _require(isinstance(field, dict), "Invalid layout field.")
    _require(not (set(field) - FIELD_KEYS), "Unknown layout field setting.")
    _require(
        _is_text(field.get("column_id"), LABEL_LENGTH)
        and _is_text(field.get("column_name"), TEXT_LENGTH),
        "A layout field needs a column.",
    )
    _require(_is_text(field.get("view"), 40), "Invalid view of a layout field.")
    _require(field.get("side") in ("left", "right"), "Invalid side of a layout field.")
    for key in ("hidden", "collapsed"):
        _require(
            isinstance(field.get(key, False), bool), "Invalid layout field setting."
        )
    _require(
        _is_text(field.get("label", ""), LABEL_LENGTH, blank=True),
        "Invalid label of a layout field.",
    )


def _check_control(control):
    _require(isinstance(control, dict), "Invalid layout button.")
    kind = control.get("kind")
    _require(
        isinstance(kind, str) and kind in CONTROL_KEYS, "Unknown layout button kind."
    )
    _require(
        not (set(control) - {"id", "label", "kind"} - CONTROL_KEYS[kind]),
        "Unknown layout button setting.",
    )
    _require(
        _is_text(control.get("id"), LABEL_LENGTH)
        and _is_text(control.get("label"), LABEL_LENGTH),
        "A layout button needs a label.",
    )
    # A status or tag that a version save refuses would block every other change
    # of the person who presses the button, so the layout is refused instead.
    if kind == "set_field":
        _require(
            _is_text(control.get("column_id"), LABEL_LENGTH)
            and isinstance(control.get("value"), (str, int, float, bool)),
            "A layout button needs a column and a value.",
        )
    elif kind == "set_status":
        status, reason = control.get("status"), control.get("reason", "")
        _require(
            status in ROW_STATUSES and _is_text(reason, TEXT_LENGTH, blank=True),
            "A layout button needs a row status.",
        )
        _require(
            status != ARCHIVED or reason.strip(),
            "A layout button that archives a row needs a reason.",
        )
    else:
        _require(
            _is_text(control.get("tag"), MAX_TAG_LENGTH),
            f"A layout button needs a tag of at most {MAX_TAG_LENGTH} characters.",
        )


def _checked_renderer(renderer):
    _require(isinstance(renderer, dict), "Invalid layout renderer.")
    _require(
        not (set(renderer) - {"html", "height", "author", "sha256"}),
        "Unknown layout renderer setting.",
    )
    html = renderer.get("html")
    _require(
        isinstance(html, str) and len(html.encode()) <= RENDERER_HTML_BYTES,
        f"A layout renderer has at most {RENDERER_HTML_BYTES // 1024} KiB of HTML.",
    )
    height = renderer.get("height")
    _require(
        type(height) in (int, float) and 40 <= height <= 2000,
        "A layout renderer is 40 to 2000 pixels high.",
    )
    _require(
        _is_text(renderer.get("author", ""), TEXT_LENGTH, blank=True),
        "Invalid author of a layout renderer.",
    )
    # People agree to run this exact code; changed code must ask them again.
    return {**renderer, "sha256": hashlib.sha256(html.encode()).hexdigest()}


def validate_row_layout_state(state):
    """Check a row layout, which other people's Row tabs draw as it is stored.

    Column ids are not looked up: the Row tab matches them to the row it shows
    and skips the ones that are gone, and nothing here reads data through them.
    """
    _require(set(state) == {"layout"}, "A row layout state holds only its layout.")
    layout = state["layout"]
    _require(isinstance(layout, dict), "Invalid row layout.")
    _require(not (set(layout) - LAYOUT_KEYS), "Unknown row layout setting.")
    _require(
        type(layout.get("v")) is int and layout["v"] == 1, "Unknown row layout format."
    )
    _require(layout.get("row_kind") in ROW_KINDS, "Unknown row kind.")
    _require(
        type(layout.get("columns")) is int and layout["columns"] in (1, 2),
        "A row layout has one or two columns.",
    )
    fields = layout.get("fields")
    _require(isinstance(fields, list), "A row layout needs its fields.")
    for field in fields:
        _check_field(field)
    controls = layout.get("controls", [])
    _require(
        isinstance(controls, list) and len(controls) <= 100, "Invalid layout buttons."
    )
    for control in controls:
        _check_control(control)
    if layout.get("renderer") is None:
        return {"layout": {k: v for k, v in layout.items() if k != "renderer"}}
    return {"layout": {**layout, "renderer": _checked_renderer(layout["renderer"])}}
