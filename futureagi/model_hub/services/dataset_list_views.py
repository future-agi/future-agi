"""Saved views of a workspace's dataset list, private or shared with the workspace.

A dataset's own views are stored with the dataset; these belong to no dataset, so
they are kept with the workspace's other saved views (tracer SavedView) under a
tab type of their own, which the Observe views never list.
"""

import json

from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from tracer.models.saved_view import SavedView

LIST_SURFACE = "datasetList"
# SavedView's visibilities: here "project" is the whole workspace.
SHARED, PRIVATE = "project", "personal"
STATE_BYTES = 64 * 1024
# What the page puts back (datasetListView.js savedListState) and its columns.
STATE_TYPES = {
    "q": str,
    "sort": str,
    "size": int,
    "f": str,
    "group": str,
    "starred": bool,
}


def check_list_state(state):
    """Refuse a state the list page could not have saved."""
    if not isinstance(state, dict) or set(state) - {*STATE_TYPES, "layout"}:
        raise ValidationError({"state": "Unknown dataset list state."})
    for key, kind in STATE_TYPES.items():
        if key in state and type(state[key]) is not kind:
            raise ValidationError({"state": f"Invalid {key} of a dataset list view."})
    if not isinstance(state.get("layout", {}), dict):
        raise ValidationError({"state": "Invalid layout of a dataset list view."})
    try:
        text = json.dumps(state, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        text = b"\\u0000"
    if b"\\u0000" in text:
        raise ValidationError(
            {"state": "View state has characters that cannot be stored."}
        )
    if len(text) > STATE_BYTES:
        raise ValidationError(
            {"state": f"A view state has at most {STATE_BYTES // 1024} KiB."}
        )


def list_views(workspace, user):
    """The person's own views of this workspace's list and the shared ones."""
    return (
        SavedView.all_objects.filter(
            workspace=workspace,
            project__isnull=True,
            tab_type=SavedView.DATASET_LIST_TAB,
        )
        .filter(Q(created_by=user) | Q(visibility=SHARED))
        .select_related("created_by")
        .order_by("created_at", "id")
    )


def locked_list_view(workspace, user, view_id, **state):
    return get_object_or_404(
        list_views(workspace, user).select_for_update(of=("self",)),
        id=view_id,
        **state,
    )


def shown_list_view(view):
    return {"surface": LIST_SURFACE, "name": view.name, "state": view.config}


def create_list_view(workspace, user, *, name, state, shared):
    return SavedView.objects.create(
        workspace=workspace,
        created_by=user,
        name=name,
        tab_type=SavedView.DATASET_LIST_TAB,
        visibility=SHARED if shared else PRIVATE,
        config=state,
    )
