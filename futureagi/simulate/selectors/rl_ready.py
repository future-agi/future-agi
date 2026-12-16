"""Selectors for ready (system) RL releases and their caller-visible access."""

from __future__ import annotations

from django.conf import settings
from django.db.models import QuerySet

from simulate.models import HarnessSuiteRelease, RlSession
from simulate.services import rl_corpora, rl_sessions


def ready_access_release(
    request, suite_release_id
) -> tuple[HarnessSuiteRelease, QuerySet[RlSession]] | None:
    """Return ``(suite, sessions)`` for the RL access screen of a ready release, or ``None``
    when the release does not exist or is withheld with no live sessions for this caller."""
    suite = next(
        (
            suite
            for suite in rl_sessions.ready_suites(include_withheld=True)
            if suite.id == suite_release_id
        ),
        None,
    )
    is_byo = False
    if suite is None and getattr(settings, "RL_BYO_CORPORA", False):
        organization = rl_sessions.request_organization(request)
        suite = next(
            (
                candidate
                for candidate in rl_corpora.byo_corpus_suites(organization)
                if candidate.id == suite_release_id
            ),
            None,
        )
        is_byo = suite is not None
    if suite is None:
        return None
    sessions = rl_sessions.rl_scope(
        request,
        RlSession.no_workspace_objects.filter(
            suite_release=suite,
            locked_version__isnull=True,
            test_evaluation__isnull=True,
        ),
        "locked_version__environment_id",
    ).exclude(task="", state__in=(RlSession.State.CLOSED, RlSession.State.EXPIRED))
    if (
        not is_byo
        and rl_sessions.is_ready_withheld(suite)
        and not sessions.filter(state__in=rl_sessions.LIVE_STATES).exists()
    ):
        return None
    return suite, sessions
