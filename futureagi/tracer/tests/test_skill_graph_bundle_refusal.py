"""The synchronous chart bundle degrades on a Skills replay-size refusal.

A Skills load filter compiles to an exact replay with a fixed key budget; past
it the statement raises the compiler's throwIf. The single-metric path already
maps that refusal; the bundle (project charts, SYSTEM_METRICS) must degrade the
same way instead of surfacing HTTP 500, while unrelated errors still raise.
The bundle reader is stubbed to raise the typed replay-budget error.
"""

from __future__ import annotations

import uuid

import pytest

from tracer.services.trajectdb import graph_dispatch
from tracer.services.trajectdb.skill_replay_errors import SkillReplayBudgetExceeded

_OVERFLOW = (
    "Code: 395. DB::Exception: Skill load replay key budget exceeded: while "
    "executing 'FUNCTION throwIf(...)'. (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"
)


def _bundle(monkeypatch, exc):
    class _Reader:
        def system_metrics(self):
            raise exc

    monkeypatch.setattr(
        graph_dispatch,
        "_charts",
        lambda *_args, **_kwargs: _Reader(),
    )
    return graph_dispatch.fetch_all_system_metrics_ch(
        analytics=object(),
        project_id=str(uuid.uuid4()),
        filters=[],
        interval="hour",
    )


def test_skill_replay_refusal_degrades_the_bundle(monkeypatch):
    response = _bundle(monkeypatch, SkillReplayBudgetExceeded(_OVERFLOW))
    # On 14bba335 this raised the driver error, which the view turns into 500.
    assert response["query_status"] == "degraded"
    # The API contract's "read too large; narrow it" code.
    assert response["query_error_code"] == "read_budget_exceeded"
    assert response["query_complete"] is False


def test_unrelated_throw_if_still_raises(monkeypatch):
    unrelated = RuntimeError(
        "Value passed to the overflow guard is non-zero"
    )
    with pytest.raises(RuntimeError):
        _bundle(monkeypatch, unrelated)
