"""Selectors for ready (system) RL releases and their caller-visible access."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any

from django.conf import settings
from django.db.models import QuerySet

from simulate.models import HarnessSuiteRelease, RlSession
from simulate.models.harness_versioning import TaskSplit
from simulate.selectors.agent_environments import in_scope
from simulate.services import rl_corpora, rl_sessions


def ready_suite_split_counts(
    suite: HarnessSuiteRelease,
    playable: rl_sessions.Playable | None = None,
) -> dict[str, int]:
    """Effective ``{split: count}`` for a ready release, matching the RL trainer door.

    Corpus releases with ``playable.evaluation_only`` are refused by
    ``rl_sessions.open_session_for`` and report ``train == 0``; all other ready
    suites use ``playable.split_counts()`` directly.
    """
    resolved = playable or rl_sessions.Playable.of_release(suite)
    raw = resolved.split_counts()
    train_count = (
        0 if resolved.evaluation_only else int(raw.get(TaskSplit.TRAIN, 0) or 0)
    )
    test_count = int(raw.get(TaskSplit.TEST, 0) or 0)
    counts: dict[str, int] = {}
    if train_count > 0:
        counts[TaskSplit.TRAIN] = train_count
    if test_count > 0:
        counts[TaskSplit.TEST] = test_count
    return counts


def _candidate_ready_suites(
    organization: Any, *, suite_ids: Collection[Any] | None = None
) -> list[tuple[HarnessSuiteRelease, bool]]:
    """Return ``(suite, is_byo)`` candidates bounded to ``suite_ids`` when supplied."""
    wanted_list = list(suite_ids) if suite_ids is not None else None
    if wanted_list is not None and not wanted_list:
        return []
    wanted_str = {str(sid) for sid in wanted_list} if wanted_list is not None else None

    found: dict[str, tuple[HarnessSuiteRelease, bool]] = {}
    for suite in rl_sessions.ready_suites(suite_ids=wanted_list, include_withheld=True):
        sid = str(suite.id)
        if wanted_str is None or sid in wanted_str:
            found[sid] = (suite, False)

    if getattr(settings, "RL_BYO_CORPORA", False) and organization is not None:
        remaining = (
            [sid for sid in wanted_list if str(sid) not in found]
            if wanted_list is not None
            else None
        )
        if remaining is None or remaining:
            for suite in rl_corpora.byo_corpus_suites(
                organization, suite_ids=remaining
            ):
                sid = str(suite.id)
                if wanted_str is None or sid in wanted_str:
                    found.setdefault(sid, (suite, True))
    return list(found.values())


def ready_access_release(
    request, suite_release_id
) -> tuple[HarnessSuiteRelease, QuerySet[RlSession]] | None:
    """Return ``(suite, sessions)`` for the RL access screen of a ready release, or ``None``
    when the release does not exist or is withheld with no live sessions for this caller."""
    organization = rl_sessions.request_organization(request)
    candidates = _candidate_ready_suites(organization, suite_ids=[suite_release_id])
    if not candidates:
        return None
    suite, is_byo = candidates[0]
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


def trainable_ready_splits(
    organization: Any,
    workspace: Any = None,
    *,
    suite_ids: Collection[Any] | None = None,
) -> dict[str, dict[str, int]]:
    """Return ``{str(suite.id): split_counts}`` for ready releases trainable by this caller.

    Single source of truth shared with ``ReadyRlAccessView``: applies the same
    ``ready_suites`` / ``byo_corpus_suites`` / withheld live-session escape /
    ``playable.evaluation_only`` rules and returns only suites with ``train > 0``.
    """
    candidates = _candidate_ready_suites(organization, suite_ids=suite_ids)
    if not candidates:
        return {}
    withheld_ids = [
        suite.id
        for suite, is_byo in candidates
        if not is_byo and rl_sessions.is_ready_withheld(suite)
    ]
    live_withheld_ids: set[Any] = set()
    if withheld_ids and organization is not None:
        live_withheld_ids = set(
            RlSession.no_workspace_objects.filter(
                in_scope(workspace),
                organization=organization,
                suite_release_id__in=withheld_ids,
                locked_version__isnull=True,
                test_evaluation__isnull=True,
                state__in=rl_sessions.LIVE_STATES,
            ).values_list("suite_release_id", flat=True)
        )
    result: dict[str, dict[str, int]] = {}
    for suite, is_byo in candidates:
        if (
            not is_byo
            and rl_sessions.is_ready_withheld(suite)
            and suite.id not in live_withheld_ids
        ):
            continue
        counts = ready_suite_split_counts(suite)
        if counts.get(TaskSplit.TRAIN, 0) > 0:
            result[str(suite.id)] = counts
    return result
