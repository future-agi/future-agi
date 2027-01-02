"""Tests for the falcon_bridge — no duplicate reasoning, billing from the worker."""

from unittest.mock import patch

import pytest

from ee.agenthub.cluster_rca.constants import Confidence
from ee.agenthub.cluster_rca.falcon_bridge import _format_synthesis_message
from ee.agenthub.cluster_rca.types import ClusterAnalysisResult, ClusterSynthesis


class TestFormatSynthesisMessage:
    def test_includes_synthesis_and_fix(self):
        s = ClusterSynthesis(
            synthesis="All traces fail on auth timeout.",
            fix="Increase the auth service timeout to 30s.",
            confidence=Confidence.HIGH,
        )
        msg = _format_synthesis_message(s)
        assert "auth timeout" in msg
        assert "Increase" in msg
        assert "High" in msg

    def test_no_fix_omits_fix_section(self):
        s = ClusterSynthesis(
            synthesis="Cause unclear.",
            fix="",
            confidence=Confidence.LOW,
        )
        msg = _format_synthesis_message(s)
        assert "**Fix:**" not in msg
        assert "Low" in msg

    def test_confidence_labels(self):
        for conf, label in [
            (Confidence.HIGH, "High"),
            (Confidence.MEDIUM, "Medium"),
            (Confidence.LOW, "Low"),
        ]:
            s = ClusterSynthesis(synthesis="x", fix="y", confidence=conf)
            assert label in _format_synthesis_message(s)


class TestUnresolvedClusterDoesNotFallThrough:
    """An error-cluster request must never hand the turn to plain Falcon.

    Returning None from run_cluster_rca lets the caller fall through to the
    general Falcon loop, which answers "Help me with: Cluster RCA" into a hidden
    conversation nobody reads. The user is billed for that chat, the Fix tab is
    sent frames its handler ignores, and the run ends with an empty thread that
    renders as the pre-run empty state — the cluster looks like it was never
    analysed and the failure is reported to nobody. That is the reported
    "analysis not available for this cluster".

    Cluster resolution is workspace-scoped, so a cluster whose project sits
    outside the socket's workspace reproduces this every time for that cluster.
    """

    @staticmethod
    def _ctx():
        from types import SimpleNamespace

        return SimpleNamespace(organization=object(), workspace=object())

    @staticmethod
    async def _run(context_info, resolver):
        from unittest.mock import patch

        from ee.agenthub.cluster_rca import falcon_bridge

        frames = []

        async def send_callback(frame):
            frames.append(frame)

        with patch.object(falcon_bridge, "_resolve_cluster", resolver):
            result = await falcon_bridge.run_cluster_rca(
                tool_context=TestUnresolvedClusterDoesNotFallThrough._ctx(),
                context_info=context_info,
                user_message="/cluster-rca",
                send_callback=send_callback,
            )
        return result, frames

    async def test_unresolvable_cluster_fails_the_run_instead_of_falling_through(self):
        result, frames = await self._run(
            {"entity_type": "error_cluster", "entity_id": "S-71376955"},
            lambda *a, **kw: None,
        )
        assert result is not None, "fell through to plain Falcon"
        assert result["mode"] == "cluster_rca"
        assert [f for f in frames if f.get("type") == "error"], (
            "the user was told nothing"
        )

    async def test_missing_entity_id_fails_the_run(self):
        result, frames = await self._run(
            {"entity_type": "error_cluster"},
            lambda *a, **kw: None,
        )
        assert result is not None
        assert [f for f in frames if f.get("type") == "error"]

    async def test_non_cluster_context_still_falls_through(self):
        """Other callers of the skill keep the old behaviour."""
        result, frames = await self._run(
            {"entity_type": "trace", "entity_id": "S-71376955"},
            lambda *a, **kw: None,
        )
        assert result is None
        assert frames == []


class TestRunClusterRcaPersistsThroughTheWorker:
    """Drive the whole bridge so the persist call site itself is exercised.

    Reverting ``run_agent``'s call site to write the synthesis directly is the
    original bug; a test that only calls the gate helper cannot see it, because
    the gate still exists and every row assertion goes through it. These go
    through ``run_cluster_rca``'s real worker thread, replacing only the agent
    class (its ``__init__`` needs a gateway client and a cluster lookup).
    """

    @staticmethod
    def _cluster():
        import uuid as _uuid
        from datetime import timedelta as _td

        from django.utils import timezone as _tz

        from accounts.models.organization import Organization as _Org
        from accounts.models.user import User as _User
        from accounts.models.workspace import Workspace as _Ws
        from model_hub.models.ai_model import AIModel as _AIModel
        from tracer.models.project import Project as _Project
        from tracer.models.trace_error_analysis import (
            ClusterSource as _CS,
        )
        from tracer.models.trace_error_analysis import (
            TraceErrorGroup as _TEG,
        )

        user = _User.objects.create_user(
            email=f"rca-e2e-{_uuid.uuid4().hex[:8]}@futureagi.com",
            password="x",
            name="Rca E2E",
        )
        org = _Org.objects.create(name=f"Rca E2E Org {_uuid.uuid4().hex[:6]}")
        ws = _Ws.objects.create(
            name="Rca E2E WS",
            organization=org,
            created_by=user,
            is_default=True,
            is_active=True,
        )
        project = _Project.objects.create(
            name="Rca E2E Project",
            organization=org,
            workspace=ws,
            model_type=_AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        now = _tz.now()
        return _TEG.objects.create(
            project=project,
            cluster_id=f"E-{_uuid.uuid4().hex[:8]}",
            error_type="auth-timeout",
            source=_CS.SCANNER,
            title="auth timeout under load",
            first_seen=now - _td(hours=6),
            last_seen=now,
            error_count=12,
            unique_traces=9,
            rca_synthesis="Earlier completed root cause.",
            rca_fix="Earlier fix.",
            rca_confidence="H",
            rca_at=now - _td(hours=1),
            rca_failures_at_run=10,
        )

    @staticmethod
    def _fake_agent_class(result, last_turn=None):
        """Stand-in whose ``run()`` returns ``result`` without any LLM call.

        ``last_turn``, when given, is called in the worker thread before
        ``run()`` returns, as the agent's last turn.
        """

        class _FakeAgent:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def run(self):
                result.kwargs = self.kwargs
                if last_turn is not None:
                    last_turn()
                return result

        return _FakeAgent

    def _drive(self, result, workspace_check=None, agent_class=None, frames=None):
        """Run ``run_cluster_rca`` for a resolved cluster and report what landed.

        Returns ``(cluster, rca_at_before, rca_trace_before, posted)``, where
        ``posted`` records every ``post_rca_comment_to_linked_issue`` call so
        a test can assert the linked-issue path itself, not just the row.
        ``frames`` (a list) collects every frame sent; the run's reply dict is
        left on ``self.reply``.
        """
        import asyncio
        from types import SimpleNamespace as _NS

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._cluster()
        before_at = cluster.rca_at
        before_trace = cluster.rca_trace
        posted: list[str] = []

        def _resolve(*a, **k):
            return str(cluster.id), str(cluster.project_id), 12

        async def send_callback(frame):
            if frames is not None:
                frames.append(frame)
            return None

        ctx = _NS(organization=object(), workspace=object())

        with (
            patch.object(_fb, "_resolve_cluster", _resolve),
            patch.object(_fb, "_can_write_cluster", return_value=True),
            # run_agent imports the class from the agent module at call time,
            # so the stand-in has to be patched there, not on the bridge.
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                agent_class or self._fake_agent_class(result),
            ),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
        ):
            reply = asyncio.run(
                _fb.run_cluster_rca(
                    tool_context=ctx,
                    context_info={
                        "entity_type": "error_cluster",
                        "entity_id": cluster.cluster_id,
                    },
                    user_message="/cluster-rca",
                    send_callback=send_callback,
                    workspace_check=workspace_check,
                )
            )
        self.reply = reply

        cluster.refresh_from_db()
        return cluster, before_at, before_trace, posted

    @pytest.mark.django_db(transaction=True)
    def test_last_resort_run_never_reaches_the_row(self):
        """The worker's persist call refuses the deterministic fallback."""
        from ee.agenthub.cluster_rca.constants import Confidence as _Conf
        from ee.agenthub.cluster_rca.types import (
            ClusterAnalysisResult as _Res,
        )
        from ee.agenthub.cluster_rca.types import (
            ClusterSynthesis as _Syn,
        )

        salvaged = _Syn(
            synthesis="A recurring failure pattern was observed across the cluster.",
            fix="Inspect the cited traces directly.",
            confidence=_Conf.LOW,
        )
        result = _Res(
            cluster_id="E-x",
            synthesis=salvaged,
            terminated_reason="synthesis_forced",
            investigation_complete=False,
            synthesis_is_last_resort=True,
        )

        cluster, before_at, before_trace, posted = self._drive(result)

        assert cluster.rca_synthesis == "Earlier completed root cause."
        assert cluster.rca_confidence == "H"
        assert cluster.rca_at == before_at, "the run reset the staleness signal"
        assert cluster.rca_trace == before_trace, "the replay trail was replaced"
        assert posted == [], "a last-resort run reached the linked ticket"

    @pytest.mark.django_db(transaction=True)
    def test_model_authored_run_reaches_the_row(self):
        from ee.agenthub.cluster_rca.constants import Confidence as _Conf
        from ee.agenthub.cluster_rca.types import (
            ClusterAnalysisResult as _Res,
        )
        from ee.agenthub.cluster_rca.types import (
            ClusterSynthesis as _Syn,
        )

        authored = _Syn(
            synthesis="Auth pool exhaustion causes the timeout.",
            fix="Enlarge the pool.",
            confidence=_Conf.MEDIUM,
        )
        result = _Res(
            cluster_id="E-x",
            synthesis=authored,
            terminated_reason="synthesis_submitted",
            investigation_complete=True,
            synthesis_is_last_resort=False,
        )

        cluster, _before_at, _before_trace, posted = self._drive(result)

        assert cluster.rca_synthesis == "Auth pool exhaustion causes the timeout."
        assert cluster.rca_confidence == "M"
        assert cluster.rca_failures_at_run == 12
        assert posted == [str(cluster.id)], "the linked ticket was not notified"

    @pytest.mark.django_db(transaction=True)
    def test_completed_low_confidence_run_still_reaches_the_row(self):
        """The maintainer's carve-out, driven through the real bridge.

        Confidence is not the gate: a completed analysis that only came out low
        still has to save and notify. The helper test pins the gate; this pins
        that the production path agrees.
        """
        from ee.agenthub.cluster_rca.constants import Confidence as _Conf
        from ee.agenthub.cluster_rca.types import (
            ClusterAnalysisResult as _Res,
        )
        from ee.agenthub.cluster_rca.types import (
            ClusterSynthesis as _Syn,
        )

        low = _Syn(
            synthesis="Two of the sampled traces time out on auth, but the third "
            "returns a provider 429, so the cluster may mix two causes.",
            fix="Split the cluster before concluding, then re-run the analysis.",
            confidence=_Conf.LOW,
        )
        result = _Res(
            cluster_id="E-x",
            synthesis=low,
            terminated_reason="synthesis_submitted",
            investigation_complete=True,
            synthesis_is_last_resort=False,
        )

        cluster, _before_at, _before_trace, posted = self._drive(result)

        assert cluster.rca_synthesis == low.synthesis
        assert cluster.rca_confidence == "L"
        assert cluster.rca_failures_at_run == 12
        assert posted == [str(cluster.id)], "the carve-out did not notify"


EARLIER_DIAGNOSIS = "Earlier completed root cause."
NEW_DIAGNOSIS = "Auth pool exhaustion causes the timeout."


def _member_socket(cluster):
    from ee.falcon_ai.tests.test_run_access import _open_socket
    from ee.falcon_ai.tests.test_workspace_memories import _member

    workspace = cluster.project.workspace
    return _open_socket(_member(cluster.project.organization, [workspace]))


def _authored_result():
    return ClusterAnalysisResult(
        cluster_id="E-x",
        synthesis=ClusterSynthesis(
            synthesis=NEW_DIAGNOSIS,
            fix="Enlarge the pool.",
            confidence=Confidence.HIGH,
        ),
        terminated_reason="synthesis_submitted",
        investigation_complete=True,
        synthesis_is_last_resort=False,
        cost_usd=0.25,
    )


class TestRunWhoseAccessEndedStoresNothing:
    """A run whose access ended stores no diagnosis; an explicit Stop alone does.

    The worker thread finishes its last turn after a stop, so it reaches the
    persist step either way. Once the consumer has stopped the run because
    access ended, or has recorded a refusal for the socket, the cluster row and
    the linked issue stay as they were: also when the refusal comes after an
    explicit Stop ended the run's task, and when it is recorded before the run
    is asked to stop. The spend of a stopped run is still billed.
    """

    _worker = TestRunClusterRcaPersistsThroughTheWorker

    def _drive(self, stop):
        """Run the bridge as the consumer starts it, and apply ``stop`` while
        the stand-in agent is in its last turn:

        - "access_ended": the consumer stops every run of the socket.
        - "explicit": the user's Stop.
        - "explicit_then_refused": the user's Stop ends the run's task, then
          the sign-in is refused.
        - "refused_while_stopping": the consumer stops every run of the
          socket while the run is still unwinding from the user's Stop.
        - "refused_before_stop": the workspace check records a refusal and the
          socket's close is still awaited; the run's worker is told, while the
          run's task is not yet asked to end.
        - "already_stopping": a run already stopping for another reason is
          then marked as stopped because access ended.
        - None: no stop.

        Returns ``(cluster, rca_at_before, posted, billed, returned)``, where
        ``billed`` holds ``(cost_usd, stopped)`` for each bill from the worker
        and ``returned`` is the result the run handed back, if it did.
        """
        import asyncio
        from types import SimpleNamespace as _NS
        from unittest.mock import AsyncMock

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._worker._cluster()
        before_at = cluster.rca_at
        posted: list[str] = []
        billed: list[tuple] = []
        applied: list[str] = []
        running: dict = {}
        consumer = _member_socket(cluster)
        consumer.close = AsyncMock()

        async def wait_for(task):
            try:
                await task
            except asyncio.CancelledError:
                pass

        async def stop_then_refuse(task):
            await consumer._cancel_agent_task(task)
            # The Stop has ended the task, so the refusal no longer reaches it.
            assert task.done() and task not in consumer._agent_runs
            await consumer._guard._revoke("token_inactive")
            assert consumer._guard.revoked

        async def refuse_while_stopping(task):
            stopping = asyncio.ensure_future(consumer._cancel_agent_task(task))
            await asyncio.sleep(0)
            # The Stop has asked the run to stop; it has not finished yet.
            assert task.cancelling() and not task.done()
            await consumer._stop_all_agent_runs()
            await stopping
            assert task._rca_access_ended.is_set()

        async def refuse_before_stop(task):
            closing = asyncio.Event()
            release = asyncio.Event()

            async def slow_close(code=None):
                closing.set()
                await release.wait()

            consumer.close = slow_close
            consumer._workspace_still_allowed = AsyncMock(return_value=False)
            running["check"] = asyncio.ensure_future(consumer._ensure_workspace())
            running["release"] = release
            await closing.wait()
            # Recorded, and the run's worker told, while the run's task has
            # not been asked to end yet.
            assert consumer._workspace_closed
            assert not task.done()
            assert not task.cancelling()
            assert task._rca_access_ended.is_set()
            assert task._rca_stop_event.is_set()

        async def mark_stopping_run(task):
            task.cancel()
            assert consumer._request_agent_cancel(task, access_ended=True)
            assert task._rca_stop_event.is_set()
            await wait_for(task)

        def last_turn():
            # Runs in the worker thread, before the stand-in returns its result.
            loop, task = running["loop"], running["task"]
            if stop == "access_ended":
                coro = consumer._stop_all_agent_runs()
            elif stop == "explicit":
                coro = consumer._cancel_agent_task(task)
            elif stop == "explicit_then_refused":
                coro = stop_then_refuse(task)
            elif stop == "refused_while_stopping":
                coro = refuse_while_stopping(task)
            elif stop == "refused_before_stop":
                coro = refuse_before_stop(task)
            elif stop == "already_stopping":
                coro = mark_stopping_run(task)
            else:
                coro = None
            if coro is not None:
                asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=10)
            applied.append(stop or "none")

        def resolve(*args, **kwargs):
            return str(cluster.id), str(cluster.project_id), 12

        async def send_callback(frame):
            return None

        async def main():
            running["loop"] = asyncio.get_running_loop()
            ctx = _NS(organization=object(), workspace=object())
            # Started as the consumer starts a run, so the run is registered
            # with the socket and carries the consumer's access callable.
            task = consumer._start_agent_run(
                _fb.run_cluster_rca(
                    tool_context=ctx,
                    context_info={
                        "entity_type": "error_cluster",
                        "entity_id": cluster.cluster_id,
                    },
                    user_message="/cluster-rca",
                    send_callback=send_callback,
                )
            )
            running["task"] = task
            await wait_for(task)
            if not task.cancelled():
                running["returned"] = task.result()
            # The worker waits for the stop from its thread; keep the loop
            # running until that has been answered.
            for _ in range(1000):
                if applied:
                    break
                await asyncio.sleep(0.01)
            if "release" in running:
                running["release"].set()
                assert await running["check"] is False

        def bill(
            organization, cost_usd, *, source_id=None, stopped=False, workspace_id=None
        ):
            billed.append((cost_usd, stopped))

        with (
            patch.object(_fb, "_resolve_cluster", resolve),
            patch.object(_fb, "_can_write_cluster", return_value=True),
            patch.object(_fb, "_bill_cost_from_thread", bill),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                self._worker._fake_agent_class(_authored_result(), last_turn),
            ),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
        ):
            # asyncio.run waits for the worker thread before it returns.
            asyncio.run(main())

        assert applied == [stop or "none"], "the stop was never applied"
        cluster.refresh_from_db()
        return cluster, before_at, posted, billed, running.get("returned")

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "stop, stopped_when_billed",
        [
            ("access_ended", True),
            ("explicit_then_refused", True),
            ("refused_while_stopping", True),
            # The socket tells the worker before it awaits its close.
            ("refused_before_stop", True),
            ("already_stopping", True),
        ],
    )
    def test_run_whose_access_ended_stores_nothing(self, stop, stopped_when_billed):
        cluster, before_at, posted, billed, _returned = self._drive(stop)

        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert cluster.rca_fix == "Earlier fix."
        assert cluster.rca_at == before_at
        assert posted == [], "the linked issue was posted to after the refusal"
        # Every run is billed once, from the worker.
        assert billed == [(0.25, stopped_when_billed)]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("stop", ["explicit", None])
    def test_explicit_stop_or_no_stop_stores_the_diagnosis(self, stop):
        cluster, _before_at, posted, billed, returned = self._drive(stop)

        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert cluster.rca_failures_at_run == 12
        assert posted == [str(cluster.id)]
        # Billed once, from the worker, with or without a stop.
        assert billed == [(0.25, stop is not None)]
        if stop is None:
            # The run hands back no cost, so the consumer bills nothing more.
            assert returned["cost_usd"] == 0.0
            assert NEW_DIAGNOSIS in returned["content"]

    @pytest.mark.django_db(transaction=True)
    def test_access_is_checked_right_before_each_write(self):
        """Ended before the persist: nothing is written. A check that fails
        counts as a refusal. Refused once the row is written: the row stays,
        the linked issue is not posted to."""
        import threading

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._worker._cluster()
        before_at = cluster.rca_at
        posted: list[str] = []

        def persist(**access):
            with patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ):
                stored = _fb.persist_run_result(
                    str(cluster.id), _authored_result(), 12, [], **access
                )
            cluster.refresh_from_db()
            return stored

        ended = threading.Event()
        ended.set()
        assert persist(access_ended=ended) is False

        def failing_check():
            raise RuntimeError("synthetic check failure")

        assert persist(access_refused=failing_check) is False
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert cluster.rca_at == before_at
        assert posted == []

        answers = iter([False, True])
        asked: list[bool] = []

        def refused_once_the_row_is_written():
            asked.append(True)
            return next(answers)

        assert persist(access_refused=refused_once_the_row_is_written) is True
        assert len(asked) == 2
        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert posted == [], "the linked issue was posted to after the refusal"


class TestEachStepWaitsForItsCheck:
    """The worker runs a step only once its start frame has been checked and
    sent.

    A step whose check did not pass does not run. After an explicit Stop
    while that check runs, or once the run's stream ended without a stop so
    the check can no longer come, the step is skipped and the run stores and
    posts nothing. Each run is billed once, from the worker.
    """

    _worker = TestRunClusterRcaPersistsThroughTheWorker

    def _drive(self, mode):
        """Run the bridge as the consumer starts it. The stand-in agent starts
        one step, records which frames had been sent when the step went on,
        and returns its result. The step's start frame is:

        - "sent": sent after a slow check.
        - "explicit_stop": held while the user's Stop ends the run.
        - "stream_failed": never sent; sending it fails and ends the stream.

        Returns ``(cluster, posted, billed, sent_when_the_step_ran)``.
        """
        import asyncio
        from types import SimpleNamespace as _NS

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._worker._cluster()
        result = _authored_result()
        posted: list[str] = []
        billed: list[tuple] = []
        sent: list[str] = []
        sent_when_the_step_ran: list[list[str]] = []
        running: dict = {}
        consumer = _member_socket(cluster)

        def last_turn():
            # Runs in the worker thread, as the agent's concluding step.
            allowed = result.kwargs["on_event"](
                "tool_call", {"tool": "submit_synthesis", "args": {}}
            )
            if allowed:
                sent_when_the_step_ran.append(list(sent))
            else:
                result.synthesis = None

        async def send_callback(frame):
            if frame["type"] != "rca_step_start":
                sent.append(frame["type"])
            elif mode == "sent":
                await asyncio.sleep(0.3)
                sent.append(frame["type"])
            elif mode == "explicit_stop":
                running["sending"].set()
                await asyncio.Event().wait()
            else:
                raise RuntimeError("synthetic send failure")

        async def main():
            running["sending"] = asyncio.Event()
            task = consumer._start_agent_run(
                _fb.run_cluster_rca(
                    tool_context=_NS(organization=object(), workspace=object()),
                    context_info={
                        "entity_type": "error_cluster",
                        "entity_id": cluster.cluster_id,
                    },
                    user_message="/cluster-rca",
                    send_callback=send_callback,
                )
            )
            if mode == "explicit_stop":
                await running["sending"].wait()
                await consumer._cancel_agent_task(task)
            try:
                await task
            except (asyncio.CancelledError, RuntimeError):
                pass

        def resolve(*args, **kwargs):
            return str(cluster.id), str(cluster.project_id), 12

        def bill(
            organization, cost_usd, *, source_id=None, stopped=False, workspace_id=None
        ):
            billed.append((cost_usd, stopped))

        with (
            patch.object(_fb, "_resolve_cluster", resolve),
            patch.object(_fb, "_can_write_cluster", return_value=True),
            patch.object(_fb, "_bill_cost_from_thread", bill),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                self._worker._fake_agent_class(result, last_turn),
            ),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
        ):
            # asyncio.run waits for the worker thread before it returns.
            asyncio.run(main())

        cluster.refresh_from_db()
        return cluster, posted, billed, sent_when_the_step_ran

    @pytest.mark.django_db(transaction=True)
    def test_step_goes_on_once_its_frame_is_sent(self):
        cluster, posted, billed, sent_when_the_step_ran = self._drive("sent")

        assert sent_when_the_step_ran == [["rca_step_start"]]
        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert posted == [str(cluster.id)]
        assert billed == [(0.25, False)]

    @pytest.mark.django_db(transaction=True)
    def test_explicit_stop_during_the_step_check_skips_that_step(self):
        cluster, posted, billed, sent_when_the_step_ran = self._drive("explicit_stop")

        assert sent_when_the_step_ran == []
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert posted == []
        assert billed == [(0.25, True)]

    @pytest.mark.django_db(transaction=True)
    def test_step_whose_check_never_comes_stores_nothing(self):
        cluster, posted, billed, sent_when_the_step_ran = self._drive("stream_failed")

        assert sent_when_the_step_ran == []
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert posted == []
        assert billed == [(0.25, True)]


class TestWorkerUsageEvent:
    """The worker's usage event carries what the consumer's own cost-based
    event carries, plus ``stopped`` for a run that was stopped."""

    @staticmethod
    def _bill(cost_usd, **kwargs):
        from types import SimpleNamespace as _NS
        from unittest.mock import MagicMock

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        config = MagicMock()
        config.calculate_ai_credits.return_value = 3.0
        with (
            patch("ee.usage.services.emitter.emit") as emit,
            patch("ee.usage.services.config.BillingConfig.get", return_value=config),
        ):
            _fb._bill_cost_from_thread(_NS(id="synthetic-org"), cost_usd, **kwargs)
        return emit, config

    @pytest.mark.parametrize("stopped", [False, True])
    def test_usage_event(self, stopped):
        emit, config = self._bill(
            0.25, source_id="synthetic-conversation", stopped=stopped
        )

        emit.assert_called_once()
        config.calculate_ai_credits.assert_called_once_with(0.25)
        event = emit.call_args[0][0]
        assert event.org_id == "synthetic-org"
        assert event.event_type == "falcon_ai_chat"
        assert event.amount == 3.0
        expected = {
            "source": "falcon_ai",
            "source_id": "synthetic-conversation",
            "workspace_id": "",
            "model_used": "cluster-rca",
            "raw_cost_usd": "0.25",
            "pricing_source": "gateway_header",
        }
        if stopped:
            expected["stopped"] = "true"
        assert event.properties == expected

    def test_usage_event_names_workspace_when_given(self):
        emit, _config = self._bill(
            0.25, source_id="synthetic-conversation", workspace_id="ws-123"
        )

        emit.assert_called_once()
        event = emit.call_args[0][0]
        assert event.properties["workspace_id"] == "ws-123"

    def test_no_spend_is_not_billed(self):
        emit, _config = self._bill(0.0, stopped=True)

        emit.assert_not_called()


class TestWorkspaceCheckThroughTheBridge:
    """The chat socket's workspace check, driven through ``run_cluster_rca``.

    The check is async, as the socket's is: the worker thread runs it on the
    event loop before each tool call, before a forced or fallback synthesis,
    and again just before it persists.
    """

    @staticmethod
    def _check(answers):
        """Async check answering from ``answers``, then False; counts calls."""
        calls = []

        async def check():
            calls.append(True)
            return answers.pop(0) if answers else False

        check.calls = calls
        return check

    @staticmethod
    def _submitted_result():
        from ee.agenthub.cluster_rca.constants import Confidence as _Conf
        from ee.agenthub.cluster_rca.types import (
            ClusterAnalysisResult as _Res,
        )
        from ee.agenthub.cluster_rca.types import (
            ClusterSynthesis as _Syn,
        )

        return _Res(
            cluster_id="E-x",
            synthesis=_Syn(
                synthesis="Auth pool exhaustion causes the timeout.",
                fix="Enlarge the pool.",
                confidence=_Conf.MEDIUM,
            ),
            terminated_reason="synthesis_submitted",
            investigation_complete=True,
            synthesis_is_last_resort=False,
        )

    @staticmethod
    def _refusal_frames(frames):
        return [
            f
            for f in frames
            if f.get("type") == "error"
            and f["data"].get("error") == "Access denied to this workspace"
        ]

    @staticmethod
    def _synthesis_frames(frames):
        return [f for f in frames if f.get("type") == "rca_synthesis"]

    @staticmethod
    def _drive_real_agent(replies, check):
        """Drive the bridge with the real ``ClusterAnalysisAgent``.

        The bridge constructs the agent, so the check reaches it through the
        agent's own constructor. Only the model, the tools and the cluster and
        schema lookups are stubbed. Returns ``(harness, (cluster, rca_at_before,
        rca_trace_before, posted), frames, executed tools, model calls)``.
        """
        from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent

        harness = TestRunClusterRcaPersistsThroughTheWorker()
        frames: list[dict] = []
        executed: list[str] = []
        model_calls: list[dict] = []

        def _model(_client, **kwargs):
            model_calls.append(kwargs)
            return replies.pop(0)

        def _execute_tool(agent, name, args):
            executed.append(name)
            if name == "submit_synthesis":
                return agent._tool_submit_synthesis(**args)
            return {"items": [], "total_count": 0}

        def _cluster_context(cluster_ref, project_id):
            return {
                "uuid": cluster_ref,
                "label": "E-BRIDGE",
                "project_id": project_id,
            }

        with (
            patch("ee.agenthub.cluster_rca.agent.call_llm_raw", side_effect=_model),
            patch(
                "ee.agenthub.cluster_rca.agent.get_gateway_client",
                return_value=object(),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.build_project_schema_context",
                return_value="",
            ),
            patch.object(
                ClusterAnalysisAgent,
                "_init_cluster_context",
                side_effect=_cluster_context,
            ),
            patch.object(ClusterAnalysisAgent, "_execute_tool", _execute_tool),
        ):
            outcome = harness._drive(
                None,
                workspace_check=check,
                agent_class=ClusterAnalysisAgent,
                frames=frames,
            )
        return harness, outcome, frames, executed, model_calls

    @pytest.mark.django_db(transaction=True)
    def test_check_failing_after_the_first_tool_stops_the_run_and_writes_nothing(
        self,
    ):
        """The real agent loop: one tool runs, then the check fails."""
        from ee.agenthub.cluster_rca.tests import test_persist_gate as _pg

        reply = _pg.TestAgentFlagsTheTextItProduced._reply
        calls = [
            _pg._call("call-1", "list", '{"dimension": "traces"}'),
            _pg._call("call-2", "submit_synthesis", _pg._SUBMIT_ARGS),
        ]
        replies = [reply(tool_calls=calls)]
        check = self._check([True])
        harness, outcome, frames, executed, model_calls = self._drive_real_agent(
            replies, check
        )
        cluster, before_at, before_trace, posted = outcome

        assert executed == ["list"], "a tool ran after the workspace check failed"
        assert len(model_calls) == 1, "the model was called again"
        # One check per tool; the run already ended on it, so none at persist.
        assert len(check.calls) == 2
        assert cluster.rca_synthesis == "Earlier completed root cause."
        assert cluster.rca_at == before_at
        assert cluster.rca_trace == before_trace
        assert posted == [], "the linked issue was posted to"
        assert self._refusal_frames(frames), "the refusal was not sent"
        assert not self._synthesis_frames(frames)
        assert harness.reply["content"] == ""
        assert harness.reply["workspace_unavailable"] is True

    @pytest.mark.django_db(transaction=True)
    def test_submitted_synthesis_is_not_shown_when_the_persist_check_fails(self):
        """The real agent submits a synthesis, then the workspace goes before
        persist. The synthesis frame was held, so the refused run shows none."""
        from ee.agenthub.cluster_rca.tests import test_persist_gate as _pg

        reply = _pg.TestAgentFlagsTheTextItProduced._reply
        submit = _pg._call("call-1", "submit_synthesis", _pg._SUBMIT_ARGS)
        replies = [reply(tool_calls=[submit])]
        # Before the submit_synthesis call, then just before persist.
        check = self._check([True, False])
        harness, outcome, frames, executed, _model_calls = self._drive_real_agent(
            replies, check
        )
        cluster, before_at, before_trace, posted = outcome

        assert executed == ["submit_synthesis"]
        assert len(check.calls) == 2, "the persist-time check did not run"
        assert not self._synthesis_frames(frames), "a refused synthesis was shown"
        assert "Auth pool exhaustion" not in repr(frames), "terminal args were streamed"
        assert harness.reply["tool_calls"] == [], "terminal args reached the chat log"
        assert self._refusal_frames(frames)
        assert cluster.rca_synthesis == "Earlier completed root cause."
        assert cluster.rca_at == before_at
        assert cluster.rca_trace == before_trace
        assert posted == []
        assert harness.reply["content"] == ""
        assert harness.reply["workspace_unavailable"] is True

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        ("answers", "expected_checks"),
        [
            pytest.param([True, False, True], 2, id="before-fallback"),
            pytest.param([True, True, False], 3, id="before-persist"),
        ],
    )
    def test_fallback_is_not_shown_after_refusal(self, answers, expected_checks):
        """Refuse either before the fallback or after the agent emitted it."""
        from ee.agenthub.cluster_rca.tests import test_persist_gate as _pg

        reply = _pg.TestAgentFlagsTheTextItProduced._reply
        replies = [reply(finish="stop"), reply(finish="stop")]
        check = self._check(answers.copy())
        harness, outcome, frames, executed, model_calls = self._drive_real_agent(
            replies, check
        )
        cluster, before_at, before_trace, posted = outcome

        assert executed == []
        assert len(model_calls) == 2, "the forced call did not go out"
        assert len(check.calls) == expected_checks
        assert not self._synthesis_frames(frames), "the fallback was shown"
        assert self._refusal_frames(frames)
        assert cluster.rca_synthesis == "Earlier completed root cause."
        assert cluster.rca_at == before_at
        assert cluster.rca_trace == before_trace
        assert posted == []
        assert harness.reply["content"] == ""
        assert harness.reply["workspace_unavailable"] is True

    @pytest.mark.django_db(transaction=True)
    def test_submitted_synthesis_is_shown_once_the_persist_check_passes(self):
        from ee.agenthub.cluster_rca.tests import test_persist_gate as _pg

        reply = _pg.TestAgentFlagsTheTextItProduced._reply
        submit = _pg._call("call-1", "submit_synthesis", _pg._SUBMIT_ARGS)
        replies = [reply(tool_calls=[submit])]
        check = self._check([True, True])
        harness, outcome, frames, executed, _model_calls = self._drive_real_agent(
            replies, check
        )
        cluster, _before_at, _before_trace, posted = outcome

        assert executed == ["submit_synthesis"]
        assert len(check.calls) == 2
        assert [f["type"] for f in frames if f["type"] != "rca_status"] == [
            "rca_step_start",
            "rca_synthesis",
            "rca_step_result",
        ]
        [shown] = self._synthesis_frames(frames)
        assert "Auth pool exhaustion" in shown["data"]["synthesis"]
        assert not self._refusal_frames(frames)
        assert cluster.rca_synthesis == "Auth pool exhaustion causes the timeout."
        assert posted == [str(cluster.id)]
        assert "workspace_unavailable" not in harness.reply

    @pytest.mark.django_db(transaction=True)
    def test_check_failing_before_persist_writes_nothing(self):
        """A finished run whose workspace is gone by persist time."""
        harness = TestRunClusterRcaPersistsThroughTheWorker()
        frames: list[dict] = []
        check = self._check([])

        cluster, before_at, before_trace, posted = harness._drive(
            self._submitted_result(), workspace_check=check, frames=frames
        )

        assert len(check.calls) == 1, "the persist-time check did not run"
        assert cluster.rca_synthesis == "Earlier completed root cause."
        assert cluster.rca_at == before_at
        assert cluster.rca_trace == before_trace
        assert posted == []
        assert self._refusal_frames(frames)
        assert harness.reply["content"] == ""
        assert harness.reply["workspace_unavailable"] is True

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("times_out", [False, True], ids=["error", "timeout"])
    def test_inconclusive_persist_check_ends_only_the_turn(self, times_out):
        import asyncio

        from ee.agenthub.cluster_rca import falcon_bridge

        async def check():
            if times_out:
                await asyncio.sleep(0.1)
                return True
            raise RuntimeError("synthetic lookup detail")

        harness = TestRunClusterRcaPersistsThroughTheWorker()
        frames = []
        billed: list[float] = []
        result = self._submitted_result()
        result.cost_usd = 0.25
        timeout = 0 if times_out else 30

        def bill(organization, cost_usd, **details):
            billed.append(cost_usd)

        with (
            patch.object(falcon_bridge, "_WORKSPACE_CHECK_TIMEOUT_S", timeout),
            patch.object(falcon_bridge, "_bill_cost_from_thread", bill),
        ):
            cluster, before_at, before_trace, posted = harness._drive(
                result, workspace_check=check, frames=frames
            )

        assert not harness.reply.get("workspace_unavailable")
        assert harness.reply["content"] == ""
        # The incurred spend is billed once, from the worker; the reply carries
        # none, so the consumer bills nothing more.
        assert billed == [result.cost_usd]
        assert harness.reply["cost_usd"] == 0.0
        assert [f["data"]["error"] for f in frames if f["type"] == "error"] == [
            "Could not verify workspace access. Please try again."
        ]
        assert cluster.rca_synthesis == "Earlier completed root cause."
        assert cluster.rca_at == before_at
        assert cluster.rca_trace == before_trace
        assert posted == []

    @pytest.mark.django_db(transaction=True)
    def test_check_passing_persists_as_before(self):
        harness = TestRunClusterRcaPersistsThroughTheWorker()
        frames: list[dict] = []
        check = self._check([True])

        cluster, _before_at, _before_trace, posted = harness._drive(
            self._submitted_result(), workspace_check=check, frames=frames
        )

        assert len(check.calls) == 1
        assert cluster.rca_synthesis == "Auth pool exhaustion causes the timeout."
        assert posted == [str(cluster.id)]
        assert not self._refusal_frames(frames)
        assert "workspace_unavailable" not in harness.reply
        assert "Auth pool exhaustion" in harness.reply["content"]


class TestHeldTerminalStepThroughTheConsumer:
    """The production combination: the consumer starts the run and the bridge
    gets the workspace check the consumer's agent loop passes it, so the
    terminal step's start frame is held until the run ends.

    The worker releases that step only once it has read the run's access
    itself (``_deferred_step_allowed``). A refusal the socket has recorded
    while its close is still awaited, so before the run is asked to end,
    declines the step and sets the run's ``stop_event``: no held frame is sent,
    nothing is stored or posted, and the run is billed once, from the worker.
    The bridge's own workspace check still passes here, as it does for a
    refused sign-in. With access allowed, the held frames go out in order and
    the diagnosis is stored.
    """

    _worker = TestRunClusterRcaPersistsThroughTheWorker

    def _drive(self, access):
        """Run the bridge as the consumer starts it. In the worker thread the
        stand-in agent asks to run the terminal step, then returns its result.
        ``access`` is:

        - "refused": before the step, the socket records a sign-in refusal
          and its close is still awaited, so the run has not been asked to end.
        - "allowed": nothing changes.

        The stand-in returns its diagnosis whether or not the step went on, so
        a row that stays as it was stays because of the run's access alone.

        Returns ``(cluster, before, posted, billed, frames, steps, running)``.
        ``before`` is the row's ``(rca_at, rca_trace)``. ``steps`` holds
        ``(allowed, stop_event set, access reads so far)`` as seen right after
        the step was asked for. ``billed`` holds, for each bill from the
        worker, its cost, its ``stopped`` flag and whether the worker thread
        sent it.
        """
        import asyncio
        import threading
        from types import SimpleNamespace as _NS

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._worker._cluster()
        before = (cluster.rca_at, cluster.rca_trace)
        result = _authored_result()
        posted: list[str] = []
        billed: list[tuple] = []
        frames: list[dict] = []
        steps: list[tuple] = []
        reads: list[bool] = []
        running: dict = {}
        consumer = _member_socket(cluster)
        read_access = consumer._worker_access_refused

        def counted_access_read():
            # The consumer hands this to each run it starts; the worker calls
            # it to read the run's access.
            reads.append(True)
            return read_access()

        consumer._worker_access_refused = counted_access_read

        async def record_sign_in_refusal(task):
            closing = asyncio.Event()
            release = asyncio.Event()

            async def slow_close(code=None):
                closing.set()
                await release.wait()

            consumer.close = slow_close
            running["release"] = release
            running["revocation"] = asyncio.ensure_future(
                consumer._guard._revoke("token_inactive")
            )
            await closing.wait()
            # Recorded on the socket, while the run has not been asked to end.
            running["recorded"] = (
                consumer._access_refused(),
                task.done(),
                task._rca_stop_event.is_set(),
                task._rca_access_ended.is_set(),
            )
            running[
                "workspace_check_passed"
            ] = await consumer._workspace_still_allowed()

        def last_turn():
            # Runs in the worker thread, as the agent's concluding step. It
            # only records what it sees: a failure here would end the run as
            # an error instead.
            loop, task = running["loop"], running["task"]
            running["worker"] = threading.current_thread()
            if access == "refused":
                coro = record_sign_in_refusal(task)
                asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=10)
            on_event = result.kwargs["on_event"]
            allowed = on_event(
                "tool_call",
                {"tool": "submit_synthesis", "args": {"synthesis": NEW_DIAGNOSIS}},
            )
            steps.append((allowed, result.kwargs["stop_event"].is_set(), len(reads)))
            if allowed:
                # The step ran: its synthesis and its result follow it, held.
                on_event("synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "H"})
                on_event(
                    "tool_result",
                    {"tool": "submit_synthesis", "result": {"accepted": True}},
                )

        def resolve(*args, **kwargs):
            return str(cluster.id), str(cluster.project_id), 12

        async def send_callback(frame):
            frames.append(frame)

        def bill(
            organization, cost_usd, *, source_id=None, stopped=False, workspace_id=None
        ):
            from_worker = threading.current_thread() is running.get("worker")
            billed.append((cost_usd, stopped, from_worker))

        async def main():
            running["loop"] = asyncio.get_running_loop()
            task = consumer._start_agent_run(
                _fb.run_cluster_rca(
                    tool_context=_NS(organization=object(), workspace=object()),
                    context_info={
                        "entity_type": "error_cluster",
                        "entity_id": cluster.cluster_id,
                    },
                    user_message="/cluster-rca",
                    send_callback=send_callback,
                    # As the consumer's agent loop passes it.
                    workspace_check=consumer._workspace_still_allowed,
                )
            )
            running["task"] = task
            # A bounded wait, as above: the run has to end by itself.
            for _ in range(1000):
                if task.done():
                    break
                await asyncio.sleep(0.01)
            running["ended"] = task.done()
            if task.done() and not task.cancelled():
                running["returned"] = task.result()
            if "release" in running:
                # Let the socket's close, and the rest of the revocation, finish.
                running["release"].set()
                await running["revocation"]

        with (
            patch.object(_fb, "_resolve_cluster", resolve),
            patch.object(_fb, "_can_write_cluster", return_value=True),
            patch.object(_fb, "_bill_cost_from_thread", bill),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                self._worker._fake_agent_class(result, last_turn),
            ),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
        ):
            # asyncio.run waits for the worker thread before it returns.
            asyncio.run(main())

        cluster.refresh_from_db()
        return cluster, before, posted, billed, frames, steps, running

    @pytest.mark.django_db(transaction=True)
    def test_refusal_recorded_before_the_held_step_declines_it(self):
        cluster, before, posted, billed, frames, steps, run = self._drive("refused")

        # Recorded on the socket; the run had not been asked to end.
        assert run["recorded"] == (True, False, False, False)
        assert run["workspace_check_passed"] is True
        # _deferred_step_allowed read the run's access once, declined the step
        # and set ``stop_event``.
        assert steps == [(False, True, 1)]
        assert frames == [], "a held frame was sent after the refusal"
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert cluster.rca_fix == "Earlier fix."
        assert (cluster.rca_at, cluster.rca_trace) == before
        assert posted == [], "the linked issue was posted to after the refusal"
        # Billed once, from the worker. The run hands back no result, so the
        # consumer bills nothing more.
        assert billed == [(0.25, True, True)]
        assert run["ended"], "the run did not end"
        assert "returned" not in run

    @pytest.mark.django_db(transaction=True)
    def test_allowed_held_step_is_sent_and_stored(self):
        cluster, _before, posted, billed, frames, steps, run = self._drive("allowed")

        # The step went on only once the worker had read the run's access.
        assert steps == [(True, False, 1)]
        assert [f["type"] for f in frames] == [
            "rca_step_start",
            "rca_synthesis",
            "rca_step_result",
        ]
        assert frames[0]["data"]["tool"] == "submit_synthesis"
        assert frames[1]["data"]["synthesis"] == NEW_DIAGNOSIS
        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert cluster.rca_failures_at_run == 12
        assert [entry["type"] for entry in cluster.rca_trace] == [
            "step_start",
            "synthesis",
            "step_result",
        ]
        assert posted == [str(cluster.id)]
        # Billed once, from the worker. The run hands back no cost, so the
        # consumer bills nothing more.
        assert billed == [(0.25, False, True)]
        assert run["ended"], "the run did not end"
        assert run["returned"]["cost_usd"] == 0.0
        assert NEW_DIAGNOSIS in run["returned"]["content"]


class TestClusterAnalysisTurnThroughTheConsumer:
    """The consumer's own chat turn runs the bridge, as a turn with the
    cluster-rca skill does.

    ``FalconAIConsumer._run_agent`` sends each frame on the socket and appends
    it to the replay buffer, and the bridge gets the workspace check the
    consumer's agent loop passes it, so frames that carry the diagnosis are
    kept back until the run ends. The worker reads the run's access before
    those frames go out and as each step is released, and its own database
    connection ends with the run.
    """

    _worker = TestRunClusterRcaPersistsThroughTheWorker

    def _drive(
        self,
        cluster,
        consumer,
        last_turn,
        *,
        workspace_check=None,
        on_frame=None,
        after_run=None,
        worker_bills=None,
    ):
        """Run one turn through ``consumer._run_agent``, the real bridge and
        its worker thread.

        Only the analysis agent, the transport and the replay buffer are
        stand-ins: in the worker thread the agent's ``run`` calls
        ``last_turn`` with the agent's arguments and returns what that
        returns. ``workspace_check`` replaces the check the bridge gets from
        the agent loop. ``on_frame`` is awaited with each frame as it is
        delivered, and ``after_run`` once the run has ended, both inside the
        event loop. The worker's bills are appended to ``worker_bills`` when
        given.

        Returns the types of the frames delivered and of those appended to
        the replay buffer, the stream statuses, the worker's bills as
        ``(cost_usd, details)`` pairs, the clusters posted to a linked issue,
        the saved answers and the conversation.
        """
        import asyncio
        import uuid
        from types import SimpleNamespace as _NS
        from unittest.mock import AsyncMock

        from ee.agenthub.cluster_rca import falcon_bridge as _fb
        from ee.falcon_ai.tests.test_run_access import _saved_answers
        from ee.falcon_ai.tests.test_workspace_memories import _conversation

        conversation = _conversation(
            consumer.user, consumer.organization, consumer.workspace
        )
        worker_bills = [] if worker_bills is None else worker_bills
        delivered: list[str] = []
        posted: list[str] = []
        running: dict = {}

        class StandInAnalysis:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

            def run(self):
                return last_turn(self.kwargs)

        async def analyse(**kwargs):
            return await _fb.run_cluster_rca(
                tool_context=_NS(
                    user=consumer.user,
                    organization=consumer.organization,
                    workspace=consumer.workspace,
                ),
                context_info={
                    "entity_type": "error_cluster",
                    "entity_id": cluster.cluster_id,
                },
                user_message="/cluster-rca",
                send_callback=kwargs["send_callback"],
                # As the consumer's agent loop passes it.
                workspace_check=workspace_check or consumer._workspace_still_allowed,
            )

        async def deliver(frame, **kwargs):
            delivered.append(frame["type"])
            if on_frame is not None:
                await on_frame(frame)

        async def main():
            task = consumer._start_agent_run(
                consumer._run_agent(str(conversation.id), "/cluster-rca", "general")
            )
            # A bounded wait: the run has to end by itself.
            for _ in range(1000):
                if task.done():
                    break
                await asyncio.sleep(0.01)
            running["ended"] = task.done()
            if after_run is not None:
                await after_run()

        def resolve(*args, **kwargs):
            return str(cluster.id), str(cluster.project_id), 12

        def bill(organization, cost_usd, **details):
            worker_bills.append((cost_usd, details))

        def no_consumer_bill(*args, **kwargs):
            # The run hands back no cost; the worker bills it.
            return None

        consumer._emit_chat_usage = no_consumer_bill
        consumer._emit_chat_usage_from_cost = no_consumer_bill
        with (
            patch.object(_fb, "_resolve_cluster", resolve),
            patch.object(_fb, "_bill_cost_from_thread", bill),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent", StandInAnalysis
            ),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
            patch(
                "ee.falcon_ai.consumers.check_usage",
                return_value=_NS(allowed=True, reason=""),
            ),
            patch("ee.falcon_ai.consumers.StreamBuffer") as stream_buffer,
            patch("ee.falcon_ai.consumers.AgentLoop") as agent_loop,
            patch(
                "channels.generic.websocket.AsyncJsonWebsocketConsumer.send_json",
                AsyncMock(side_effect=deliver),
            ),
        ):
            agent = agent_loop.return_value
            agent.run = analyse
            agent.partial_content = ""
            agent.model_used = "cluster-rca"
            agent.assistant_message_id = str(uuid.uuid4())
            agent.partial_tool_calls = []
            agent.mode = "cluster_rca"
            agent.total_input_tokens = agent.total_output_tokens = 0
            agent.llm_client = _NS(_gateway_cost=0)
            # asyncio.run waits for the worker thread before it returns.
            asyncio.run(main())

        assert running["ended"], "the run did not end"
        buffer = stream_buffer.return_value
        return _NS(
            delivered=delivered,
            buffered=[c.args[0]["type"] for c in buffer.append_event.call_args_list],
            statuses=[c.args[0] for c in buffer.set_status.call_args_list],
            worker_bills=worker_bills,
            posted=posted,
            answers=_saved_answers(conversation),
            conversation=conversation,
        )

    @pytest.mark.django_db(transaction=True)
    def test_access_ended_after_the_persist_check_keeps_the_frames_back(self):
        """The workspace check right before the persist passes, and the user's
        workspace access ends just after it. No check of the socket runs in
        between, so only the worker's own reads can find it. The diagnosis
        frame kept back for that check reaches neither the socket nor the
        replay buffer, and nothing is stored or posted.

        The diagnosis comes with no step before it, as a forced synthesis
        does: the consumer checks a step's start frame as it sends it.
        """
        from asgiref.sync import sync_to_async

        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        before = (cluster.rca_at, cluster.rca_trace)
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        socket_check = consumer._workspace_still_allowed
        checks: list[bool] = []

        async def access_ends_once_checked():
            allowed = await socket_check()
            checks.append(allowed)
            await sync_to_async(_end_access)(
                "workspace_access_removed",
                consumer.user,
                consumer.organization,
                workspace,
            )
            return allowed

        def last_turn(kwargs):
            kwargs["on_event"](
                "synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "H"}
            )
            return _authored_result()

        turn = self._drive(
            cluster, consumer, last_turn, workspace_check=access_ends_once_checked
        )

        # The check right before the persist ran once, and passed.
        assert checks == [True]
        assert turn.delivered == [], "a diagnosis frame reached the socket"
        assert turn.buffered == [], "a diagnosis frame reached the replay buffer"
        cluster.refresh_from_db()
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert (cluster.rca_at, cluster.rca_trace) == before
        assert turn.posted == []
        assert turn.answers == []
        assert turn.statuses[-1] == "cancelled"
        details = {
            "source_id": str(turn.conversation.id),
            "stopped": True,
            "workspace_id": consumer.workspace.id,
        }
        assert turn.worker_bills == [(0.25, details)]

    @pytest.mark.django_db(transaction=True)
    def test_access_ended_before_an_unstored_result_keeps_the_frames_back(self):
        """The workspace check right before the persist passes, and the user's
        workspace access ends just after it. The run's synthesis is the
        last-resort text, so the persist stores nothing and makes no access
        read of its own, and nothing has marked the run's access as ended.
        Only the fresh access read at the flush finds the ended access, and
        the frame kept back for the workspace check reaches neither the
        socket nor the replay buffer.
        """
        from asgiref.sync import sync_to_async

        from ee.agenthub.cluster_rca.constants import Confidence as _Conf
        from ee.agenthub.cluster_rca.types import (
            ClusterAnalysisResult as _Res,
        )
        from ee.agenthub.cluster_rca.types import (
            ClusterSynthesis as _Syn,
        )
        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        before = (cluster.rca_at, cluster.rca_trace)
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        socket_check = consumer._workspace_still_allowed
        checks: list[bool] = []

        async def access_ends_once_checked():
            allowed = await socket_check()
            checks.append(allowed)
            await sync_to_async(_end_access)(
                "workspace_access_removed",
                consumer.user,
                consumer.organization,
                workspace,
            )
            return allowed

        def last_turn(kwargs):
            kwargs["on_event"](
                "synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "L"}
            )
            return _Res(
                cluster_id="E-x",
                synthesis=_Syn(
                    synthesis=NEW_DIAGNOSIS,
                    fix="Inspect the cited traces directly.",
                    confidence=_Conf.LOW,
                ),
                terminated_reason="synthesis_forced",
                investigation_complete=False,
                synthesis_is_last_resort=True,
                cost_usd=0.25,
            )

        turn = self._drive(
            cluster, consumer, last_turn, workspace_check=access_ends_once_checked
        )

        # The check right before the persist ran once, and passed.
        assert checks == [True]
        assert turn.delivered == [], "a diagnosis frame reached the socket"
        assert turn.buffered == [], "a diagnosis frame reached the replay buffer"
        cluster.refresh_from_db()
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert (cluster.rca_at, cluster.rca_trace) == before
        assert turn.posted == []

    @pytest.mark.django_db(transaction=True)
    def test_access_ending_inside_the_persist_keeps_the_frames_back(self):
        """Every check before the persist passes, and the user's workspace
        access ends as the persist starts, just before its locked read. That
        read stores nothing, and the diagnosis frame kept back for the
        workspace check reaches neither the socket nor the replay buffer.
        """
        from ee.agenthub.cluster_rca import falcon_bridge as _fb
        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        before = (cluster.rca_at, cluster.rca_trace)
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        real_persist = _fb.persist_run_result
        persists: list[bool] = []

        def access_ends_as_the_persist_starts(*args, **kwargs):
            _end_access(
                "workspace_access_removed",
                consumer.user,
                consumer.organization,
                workspace,
            )
            stored = real_persist(*args, **kwargs)
            persists.append(stored)
            return stored

        def last_turn(kwargs):
            kwargs["on_event"](
                "synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "H"}
            )
            return _authored_result()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(_fb, "persist_run_result", access_ends_as_the_persist_starts)
            turn = self._drive(cluster, consumer, last_turn)

        # The persist ran once, and its locked read stored nothing.
        assert persists == [False]
        assert turn.delivered == [], "a diagnosis frame reached the socket"
        assert turn.buffered == [], "a diagnosis frame reached the replay buffer"
        cluster.refresh_from_db()
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert (cluster.rca_at, cluster.rca_trace) == before
        assert turn.posted == []

    @pytest.mark.django_db(transaction=True)
    def test_access_ending_after_the_write_keeps_the_frames_back(self):
        """The persist's locked read passes and the diagnosis is stored, then
        the user's workspace access ends before the read that follows the
        write. That read skips the linked-issue post, and the diagnosis frame
        kept back for the workspace check reaches neither the socket nor the
        replay buffer, though the stored diagnosis stays.
        """
        from ee.agenthub.cluster_rca import falcon_bridge as _fb
        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        real_persist = _fb.persist_run_result
        real_check = _fb._access_has_ended
        persists: list[tuple[bool, int]] = []

        def access_ends_after_the_write(*args, **kwargs):
            reads: list[int] = []

            def check(access_ended, access_refused):
                reads.append(1)
                if len(reads) == 2:
                    # The read right after the write.
                    _end_access(
                        "workspace_access_removed",
                        consumer.user,
                        consumer.organization,
                        workspace,
                    )
                return real_check(access_ended, access_refused)

            with pytest.MonkeyPatch.context() as inner:
                inner.setattr(_fb, "_access_has_ended", check)
                stored = real_persist(*args, **kwargs)
            persists.append((stored, len(reads)))
            return stored

        def last_turn(kwargs):
            kwargs["on_event"](
                "synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "H"}
            )
            return _authored_result()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(_fb, "persist_run_result", access_ends_after_the_write)
            turn = self._drive(cluster, consumer, last_turn)

        # The locked read let the write in; the read after it found the
        # access ended.
        assert persists == [(True, 2)]
        assert turn.delivered == [], "a diagnosis frame reached the socket"
        assert turn.buffered == [], "a diagnosis frame reached the replay buffer"
        cluster.refresh_from_db()
        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert turn.posted == []

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("refusal", ["workspace", "sign_in"])
    def test_refusal_while_a_step_check_waits_skips_the_step(self, refusal):
        """A step's start frame has passed its own check and is being sent
        when another check on the socket finds access ended. That check
        records the refusal and awaits the socket's close before the runs
        end, and the frame is sent meanwhile. The step does not run.

        - "workspace": the workspace check, which tells each run's worker
          before it awaits the close.
        - "sign_in": a refused sign-in, which does not, so only the worker's
          own read as the step is released finds the refusal.
        """
        import asyncio

        from asgiref.sync import sync_to_async

        from ee.falcon_ai.consumers import WORKSPACE_ACCESS_CLOSE_CODE
        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        before = (cluster.rca_at, cluster.rca_trace)
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        released: list = []
        ran: list[str] = []
        running: dict = {}

        async def refused_while_the_frame_is_sent(frame):
            if frame["type"] != "rca_step_start":
                return
            task = asyncio.current_task()
            closing = asyncio.Event()
            release = asyncio.Event()

            async def slow_close(code=None):
                running["close_code"] = code
                closing.set()
                await release.wait()

            consumer.close = slow_close
            running["release"] = release
            if refusal == "workspace":
                await sync_to_async(_end_access)(
                    "workspace_access_removed",
                    consumer.user,
                    consumer.organization,
                    workspace,
                )
                check = consumer._ensure_workspace()
            else:
                check = consumer._guard._revoke("token_inactive")
            running["check"] = asyncio.ensure_future(check)
            await closing.wait()
            # Recorded on the socket while its close is awaited; the run's
            # task has not been asked to end.
            running["recorded"] = (
                consumer._access_refused(),
                task._rca_access_ended.is_set(),
                task._rca_stop_event.is_set(),
                bool(task.cancelling()),
            )

        def last_turn(kwargs):
            # Runs in the worker thread. A step that is not kept back waits
            # for its start frame's check.
            allowed = kwargs["on_event"]("tool_call", {"tool": "list", "args": {}})
            released.append(allowed)
            if allowed:
                ran.append("list")
            return _authored_result()

        async def close_completes():
            running["release"].set()
            await running["check"]

        turn = self._drive(
            cluster,
            consumer,
            last_turn,
            on_frame=refused_while_the_frame_is_sent,
            after_run=close_completes,
        )

        assert released == [False]
        assert ran == [], "a step ran after the refusal"
        told = refusal == "workspace"
        assert running["recorded"] == (True, told, told, False)
        codes = {"workspace": WORKSPACE_ACCESS_CLOSE_CODE, "sign_in": 4001}
        assert running["close_code"] == codes[refusal]
        assert turn.delivered == ["rca_step_start"]
        cluster.refresh_from_db()
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert (cluster.rca_at, cluster.rca_trace) == before
        assert turn.posted == []
        assert turn.answers == []
        assert turn.statuses[-1] == "cancelled"
        details = {
            "source_id": str(turn.conversation.id),
            "stopped": True,
            "workspace_id": consumer.workspace.id,
        }
        assert turn.worker_bills == [(0.25, details)]

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize("close", ["closes", "fails"])
    def test_worker_database_connection_ends_with_the_run(self, close):
        """The worker reads the run's access and stores the diagnosis on a
        database connection of its own thread; that connection is closed as
        the run ends. Should closing it fail, the run still ends."""
        from django.db import DatabaseError, close_old_connections, connections

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._worker._cluster()
        consumer = _member_socket(cluster)
        worker_bills: list[tuple] = []
        worker_db: list = []

        def close_or_fail():
            # The worker bills just before it returns, so only the close as
            # the run ends comes after it.
            if close == "fails" and worker_bills:
                raise DatabaseError("synthetic close failure")
            close_old_connections()

        def last_turn(kwargs):
            # The handler's connection for the worker thread.
            worker_db.append(connections["default"])
            on_event = kwargs["on_event"]
            if on_event("tool_call", {"tool": "submit_synthesis", "args": {}}):
                on_event("synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "H"})
            return _authored_result()

        with patch.object(_fb, "close_old_connections", close_or_fail):
            turn = self._drive(cluster, consumer, last_turn, worker_bills=worker_bills)

        # Stored and billed once before the run ended, either way.
        cluster.refresh_from_db()
        assert cluster.rca_synthesis == NEW_DIAGNOSIS
        assert turn.posted == [str(cluster.id)]
        details = {
            "source_id": str(turn.conversation.id),
            "stopped": False,
            "workspace_id": consumer.workspace.id,
        }
        assert turn.worker_bills == [(0.25, details)]
        if close == "closes":
            assert turn.delivered[-1] == "done"
            [db] = worker_db
            assert db.connection is None, "the worker's connection stayed open"

    @pytest.mark.django_db(transaction=True)
    def test_refusal_before_end_of_run_flush_holds_pending_frames(self):
        """Access revoked after the persist write and post-write check, right
        before pending frames are flushed, keeps held frames off the socket and
        out of the replay buffer."""
        from ee.agenthub.cluster_rca import falcon_bridge as _fb
        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        real_persist = _fb.persist_run_result
        persists: list[bool] = []

        def persist_then_revoke(*args, **kwargs):
            stored = real_persist(*args, **kwargs)
            persists.append(stored)
            _end_access(
                "workspace_access_removed",
                consumer.user,
                consumer.organization,
                workspace,
            )
            return stored

        def last_turn(kwargs):
            on_event = kwargs["on_event"]
            if on_event(
                "tool_call",
                {"tool": "submit_synthesis", "args": {"synthesis": NEW_DIAGNOSIS}},
            ):
                on_event("synthesis", {"synthesis": NEW_DIAGNOSIS, "confidence": "H"})
                on_event(
                    "tool_result",
                    {"tool": "submit_synthesis", "result": {"accepted": True}},
                )
            return _authored_result()

        with patch.object(_fb, "persist_run_result", persist_then_revoke):
            turn = self._drive(cluster, consumer, last_turn)

        assert persists == [True]
        assert turn.delivered == [], "held frames reached the socket after refusal"
        assert turn.buffered == [], (
            "held frames reached the replay buffer after refusal"
        )

    @pytest.mark.django_db(transaction=True)
    def test_deferred_step_declined_when_stream_already_ended(self):
        """When the consumer coroutine has already stopped reading events
        (``stream_ended`` is set) without setting ``stop_event`` beforehand, a
        deferred terminal step is declined and sets both ``stop_event`` and
        ``access_ended``."""
        import asyncio
        from types import SimpleNamespace as _NS

        from ee.agenthub.cluster_rca import falcon_bridge as _fb

        cluster = self._worker._cluster()
        consumer = _member_socket(cluster)
        frames: list[dict] = []
        steps: list[tuple[bool | None, bool, bool]] = []
        running: dict = {}

        def last_turn():
            loop, task = running["loop"], running["task"]

            async def cancel_stream_only():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            asyncio.run_coroutine_threadsafe(cancel_stream_only(), loop).result(
                timeout=10
            )
            allowed = result.kwargs["on_event"](
                "tool_call",
                {"tool": "submit_synthesis", "args": {"synthesis": NEW_DIAGNOSIS}},
            )
            steps.append(
                (
                    allowed,
                    result.kwargs["stop_event"].is_set(),
                    task._rca_access_ended.is_set(),
                )
            )

        result = _authored_result()

        async def send_callback(frame):
            frames.append(frame)

        async def main():
            running["loop"] = asyncio.get_running_loop()
            task = consumer._start_agent_run(
                _fb.run_cluster_rca(
                    tool_context=_NS(organization=object(), workspace=object()),
                    context_info={
                        "entity_type": "error_cluster",
                        "entity_id": cluster.cluster_id,
                    },
                    user_message="/cluster-rca",
                    send_callback=send_callback,
                    workspace_check=consumer._workspace_still_allowed,
                )
            )
            running["task"] = task
            for _ in range(1000):
                if task.done():
                    break
                await asyncio.sleep(0.01)

        with (
            patch.object(
                _fb,
                "_resolve_cluster",
                lambda *a, **kw: (str(cluster.id), str(cluster.project_id), 12),
            ),
            patch.object(_fb, "_can_write_cluster", return_value=True),
            patch.object(_fb, "_bill_cost_from_thread", lambda *a, **kw: None),
            patch(
                "ee.agenthub.cluster_rca.agent.ClusterAnalysisAgent",
                self._worker._fake_agent_class(result, last_turn),
            ),
        ):
            asyncio.run(main())

        assert steps == [(False, True, True)]
        assert frames == []

    @pytest.mark.django_db(transaction=True)
    def test_real_agent_dispatch_declines_held_step_after_db_revocation(self):
        """Drive the real ``ClusterAnalysisAgent`` dispatch loop and revoke
        workspace access in PostgreSQL between ``_workspace_allows`` and the
        held ``submit_synthesis`` step. The step is never executed, no held
        frames are sent, and the cluster row stays unchanged."""
        import asyncio
        import json
        from types import SimpleNamespace as _NS

        from ee.agenthub.cluster_rca import falcon_bridge as _fb
        from ee.agenthub.cluster_rca.agent import ClusterAnalysisAgent
        from ee.falcon_ai.tests.test_run_access import _end_access

        cluster = self._worker._cluster()
        before = (cluster.rca_at, cluster.rca_trace)
        workspace = cluster.project.workspace
        consumer = _member_socket(cluster)
        frames: list[dict] = []
        posted: list[str] = []
        executed_tools: list[str] = []
        revoked = False

        tool_call = _NS(
            id="tc-submit-1",
            function=_NS(
                name="submit_synthesis",
                arguments=json.dumps(
                    {
                        "synthesis": NEW_DIAGNOSIS,
                        "fix": "Apply pool limit fix.",
                        "confidence": "high",
                    }
                ),
            ),
        )
        message = _NS(
            content=None,
            tool_calls=[tool_call],
            model_dump=lambda: {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "tc-submit-1",
                        "type": "function",
                        "function": {
                            "name": "submit_synthesis",
                            "arguments": tool_call.function.arguments,
                        },
                    }
                ],
            },
        )
        llm_reply = _NS(
            response=_NS(choices=[_NS(message=message, finish_reason="tool_calls")]),
            cost_usd=0.0,
        )

        real_workspace_allows = ClusterAnalysisAgent._workspace_allows
        real_execute_tool = ClusterAnalysisAgent._execute_tool

        def allow_then_revoke_in_db(agent_self):
            nonlocal revoked
            allowed = real_workspace_allows(agent_self)
            if allowed and not revoked:
                revoked = True
                _end_access(
                    "workspace_access_removed",
                    consumer.user,
                    consumer.organization,
                    workspace,
                )
            return allowed

        def record_execute_tool(agent_self, name, args):
            executed_tools.append(name)
            return real_execute_tool(agent_self, name, args)

        async def send_callback(frame):
            frames.append(frame)

        async def main():
            task = consumer._start_agent_run(
                _fb.run_cluster_rca(
                    tool_context=_NS(
                        user=consumer.user,
                        organization=consumer.organization,
                        workspace=workspace,
                    ),
                    context_info={
                        "entity_type": "error_cluster",
                        "entity_id": cluster.cluster_id,
                        "project_id": str(cluster.project_id),
                    },
                    user_message="/cluster-rca",
                    send_callback=send_callback,
                    workspace_check=consumer._workspace_still_allowed,
                )
            )
            try:
                await task
            except asyncio.CancelledError:
                pass

        with (
            patch(
                "ee.agenthub.cluster_rca.agent.call_llm_raw",
                return_value=llm_reply,
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.get_gateway_client",
                return_value=object(),
            ),
            patch(
                "ee.agenthub.cluster_rca.agent.build_project_schema_context",
                return_value="",
            ),
            patch.object(
                ClusterAnalysisAgent, "_workspace_allows", allow_then_revoke_in_db
            ),
            patch.object(ClusterAnalysisAgent, "_execute_tool", record_execute_tool),
            patch.object(_fb, "_bill_cost_from_thread", lambda *a, **kw: None),
            patch(
                "tracer.utils.feed.post_rca_comment_to_linked_issue",
                lambda cluster_pk: posted.append(cluster_pk) or True,
            ),
        ):
            asyncio.run(main())

        cluster.refresh_from_db()
        assert revoked is True
        assert executed_tools == [], "submit_synthesis ran after DB revocation"
        assert [
            f["type"]
            for f in frames
            if f["type"] in ("rca_step_start", "rca_synthesis", "rca_step_result")
        ] == []
        assert cluster.rca_synthesis == EARLIER_DIAGNOSIS
        assert (cluster.rca_at, cluster.rca_trace) == before
        assert posted == []
