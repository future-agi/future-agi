"""EE's r2.1b settled-entry stream (FA-8a), under
/agentcc/managed-credits/settled-entries/. EE's service credential only."""

from django.urls import path

from agentcc.views.settled_entries import (
    SettledEntriesAckView,
    SettledEntriesListView,
    SettledEntriesRecoverView,
)

PREFIX = "managed-credits/settled-entries/"

urlpatterns = [
    path(PREFIX, SettledEntriesListView.as_view(), name="agentcc-settled-entries"),
    path(
        f"{PREFIX}ack/",
        SettledEntriesAckView.as_view(),
        name="agentcc-settled-entries-ack",
    ),
    path(
        f"{PREFIX}recover/",
        SettledEntriesRecoverView.as_view(),
        name="agentcc-settled-entries-recover",
    ),
]
