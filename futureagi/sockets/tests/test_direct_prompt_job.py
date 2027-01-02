import asyncio
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import sync_to_async

from model_hub.utils.websocket_direct_manager import WebSocketDirectManager
from sockets.prompt_stream_consumer import WS_CLOSE_CODE_PERMISSION_DENIED
from tfc.ee_gating import EEFeature, FeatureUnavailable


class TerminalDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_final_cumulative_waits_for_settled_done(self):
        for kind, activity, key in (
            ("generate", "generate_initial_prompt", "generation_id"),
            ("improve", "generate_refined_prompt", "improve_id"),
        ):
            with self.subTest(kind=kind):
                send = AsyncMock()
                mgr = WebSocketDirectManager(1, "channel", "session", None, send)
                job = mgr.direct_job = Mock(
                    kind=kind,
                    job_id="job",
                    id_field=key,
                    denied=False,
                    stop_requested=False,
                    outcome=None,
                    attached=True,
                    ensure_live=AsyncMock(return_value=True),
                )
                stage = getattr(mgr, f"send_{kind}_prompt_activity_message")
                completed = getattr(mgr, f"send_{kind}_prompt_completed_message")
                await stage("job", activity, "completed", "final", 17)
                await completed("job", "final")
                self.assertEqual(send.await_count, 0, "unsettled final frames")
                job.outcome = "done"
                await mgr.publish_terminal("done", prompt="final")
                await mgr.publish_terminal("done", prompt="final")
                await stage("job", activity, "running", "late", 18)
                frames = [call.args[0] for call in send.await_args_list]
                self.assertEqual(len(frames), 2)
                self.assertEqual(frames[0]["chunk_pos"], 17)
                self.assertEqual(frames[1]["prompt"], "final")


class RunGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_original_grant_renewed_at_frame_time_and_signal_boundaries(self):
        from sockets.direct_prompt_job import DirectPromptJob

        renew, deny = AsyncMock(return_value=True), AsyncMock()
        now = [0]
        with patch("sockets.direct_prompt_job.monotonic", lambda: now[0]):
            job = DirectPromptJob(
                "generate", "job", "ws-a", "org-a", "session", renew, deny
            )
            for _ in range(63):
                self.assertTrue(await job.ensure_live())
            renew.assert_not_awaited()
            self.assertTrue(await job.ensure_live())
            now[0] = 1
            self.assertTrue(await job.ensure_live())
            self.assertEqual(renew.await_count, 2)
            renew.side_effect = RuntimeError("test database unavailable")
            self.assertFalse(await job.ensure_live(force=True))
            self.assertFalse(await job.ensure_live())
            deny.assert_awaited_once()

    async def test_forced_signal_supersedes_pending_renewal(self):
        from sockets.direct_prompt_job import DirectPromptJob

        entered, release, signal = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls = 0

        async def renew():
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await release.wait()
                return True
            return False

        job = DirectPromptJob(
            "generate", "job", "workspace", "org", "session", renew, AsyncMock()
        )
        frame = asyncio.create_task(job.ensure_live(force=True))
        await asyncio.wait_for(entered.wait(), timeout=2)

        async def membership_change():
            signal.set()
            return await job.ensure_live(force=True)

        check = asyncio.create_task(membership_change())
        await asyncio.wait_for(signal.wait(), timeout=2)
        release.set()
        self.assertEqual(await asyncio.gather(frame, check), [False, False])
        self.assertEqual(calls, 2)


class ConsumerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from sockets.prompt_stream_consumer import PromptStreamConsumer

        consumer: Any = PromptStreamConsumer()
        self.consumer: Any = consumer
        consumer.session_uuid = "session"
        consumer.user = SimpleNamespace(id="user")
        consumer.scope = {}
        consumer.channel_name = "channel"
        consumer.channel_layer = Mock()
        consumer.send_json = AsyncMock()
        consumer.close = AsyncMock()
        consumer._resolve_workspace_and_org = AsyncMock(
            return_value=(SimpleNamespace(id="original"), "org")
        )
        consumer._renew_workspace = AsyncMock(return_value=True)
        self.enterContext(
            patch(
                "sockets.prompt_stream_consumer.database_sync_to_async",
                sync_to_async,
            )
        )
        self.check_ee = self.enterContext(
            patch(
                "sockets.prompt_stream_consumer.check_ee_feature",
                return_value=None,
            )
        )
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.manager: Any = None

    async def start(self, kind):
        async def runner(ws_manager, **kwargs):
            self.manager = ws_manager
            await ws_manager.announce_started()
            self.started.set()
            await self.release.wait()
            ws_manager.direct_job.outcome = "done"
            await ws_manager.publish_terminal("done", prompt="Synthetic final")

        consumer = self.consumer
        payload = {
            "existing_prompt": "One",
            "improvement_requirements": "Shorter",
            "statement": "One",
        }
        with patch(f"sockets.prompt_stream_consumer.{kind}_prompt_async", runner):
            await getattr(consumer, f"handle_{kind}_prompt")(payload)
            await asyncio.wait_for(self.started.wait(), timeout=2)
        return self.manager.direct_job

    async def long_run(self, kind):
        from sockets.direct_prompt_job import DirectPromptJob

        ticks: asyncio.Queue[None] = asyncio.Queue()
        checked = asyncio.Event()
        now = [0]
        original_watch = DirectPromptJob.watch

        async def tick(interval):
            self.assertEqual(interval, 1)
            await ticks.get()

        def renew(*args):
            if now[0] > 300:
                checked.set()
            return True

        with (
            patch("sockets.direct_prompt_job.monotonic", lambda: now[0]),
            patch.object(
                DirectPromptJob, "watch", lambda job: original_watch(job, wait=tick)
            ),
        ):
            self.consumer._renew_workspace.side_effect = renew
            job = await self.start(kind)
            self.assertEqual(job.mode, "unbound")
            self.assertEqual(job.workspace_id, "original")
            self.consumer.workspace_id = "new-selection"
            now[0] = 601
            ticks.put_nowait(None)
            await asyncio.wait_for(checked.wait(), timeout=2)
            self.assertIsNone(job.outcome)
            self.assertFalse(job.task.done())
            self.release.set()
            await job.task
            self.consumer._renew_workspace.assert_awaited_with(
                "user", "original", "org"
            )
            frames = [c.args[0] for c in self.consumer.send_json.await_args_list]
            self.assertEqual(
                [f.get("type") for f in frames],
                ["execution_started", f"{kind}_prompt", f"{kind}_prompt"],
            )
            self.assertEqual(frames[-1]["prompt"], "Synthetic final")
            self.assertFalse(self.consumer._direct_jobs)

    async def test_new_unbound_generate_outlasts_300_seconds(self):
        await self.long_run("generate")

    async def test_new_unbound_improve_outlasts_300_seconds(self):
        await self.long_run("improve")

    async def test_ordinary_disconnect_detaches_authorized_run(self):
        job = await self.start("generate")
        await self.consumer.disconnect(1006)
        self.assertFalse(job.attached)
        self.assertFalse(job.denied)
        self.release.set()
        await job.task
        self.assertEqual(job.outcome, "done")
        self.consumer.send_json.assert_awaited_once()

    async def test_idle_detached_run_cancels_on_watchdog_denial(self):
        from sockets.direct_prompt_job import DirectPromptJob

        ticks: asyncio.Queue[None] = asyncio.Queue()
        original_watch = DirectPromptJob.watch
        with patch.object(
            DirectPromptJob,
            "watch",
            lambda job: original_watch(job, wait=lambda _: ticks.get()),
        ):
            job = await self.start("improve")
            await self.consumer.disconnect(1006)
            self.consumer._renew_workspace.return_value = False
            ticks.put_nowait(None)
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(job.task, timeout=2)
            self.assertTrue(job.denied)
            self.consumer.send_json.assert_awaited_once()
            self.consumer.close.assert_not_awaited()

    async def test_membership_signal_sends_correlated_denial_before_close(self):
        job = await self.start("generate")
        self.consumer._renew_workspace.return_value = False
        await self.consumer.membership_changed({"organization_id": job.org_id})
        with self.assertRaises(asyncio.CancelledError):
            await job.task
        denied = self.consumer.send_json.await_args.args[0]
        self.assertEqual(
            (denied["type"], denied["generation_id"], denied["session_uuid"]),
            ("error", job.job_id, job.session_uuid),
        )
        self.consumer.close.assert_awaited_once_with(code=4002)

    async def test_owned_stop_is_local_and_publishes_nothing_before_settlement(self):
        job = await self.start("improve")
        stop = self.consumer.handle_stop_improve_prompt
        await stop({"improve_id": job.job_id})
        await stop({"improve_id": job.job_id})
        self.assertTrue(job.stop_requested)
        self.assertTrue(await self.manager.is_improve_prompt_stopped(job.job_id))
        with self.assertRaises(asyncio.CancelledError):
            await job.task
        self.consumer.send_json.assert_awaited_once()

    async def test_pending_admission_does_not_announce_start(self):
        entered, allow = asyncio.Event(), asyncio.Event()

        async def resolve(**kwargs):
            entered.set()
            await allow.wait()
            return SimpleNamespace(id="original"), "org"

        c = self.consumer
        c._resolve_workspace_and_org = resolve
        with patch("sockets.prompt_stream_consumer.generate_prompt_async", AsyncMock()):
            start = asyncio.create_task(
                c.handle_generate_prompt({"statement": "Synthetic"})
            )
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                c.send_json.assert_not_awaited()
            finally:
                allow.set()
                await start
                tasks = tuple(c._tasks) + tuple(
                    j.task for j in getattr(c, "_direct_jobs", {}).values()
                )
                await asyncio.gather(*tasks)

    async def test_improve_enforces_optimization_entitlement_and_scopes_placeholders(
        self,
    ):
        c = self.consumer
        with (
            patch(
                "sockets.prompt_stream_consumer.uses_cloud_optimization_plan",
                return_value=True,
            ),
            patch(
                "sockets.prompt_stream_consumer.check_ee_feature",
                side_effect=FeatureUnavailable(
                    EEFeature.OPTIMIZATION, detail="unavailable"
                ),
            ) as denied_check,
            patch(
                "sockets.prompt_stream_consumer.improve_prompt_async",
                new_callable=AsyncMock,
            ) as denied_run,
        ):
            await c.handle_improve_prompt(
                {"existing_prompt": "example", "improvement_requirements": "clarify"}
            )
        denied_check.assert_called_once_with(EEFeature.OPTIMIZATION, org_id="org")
        denied_run.assert_not_awaited()
        c.close.assert_awaited_once_with(code=WS_CLOSE_CODE_PERMISSION_DENIED)
        self.assertFalse(c._direct_jobs)

        c.close.reset_mock()
        c.send_json.reset_mock()
        with (
            patch(
                "sockets.prompt_stream_consumer.replace_ids_with_column_name_async",
                new_callable=AsyncMock,
                return_value="example",
            ) as resolve,
            patch(
                "sockets.prompt_stream_consumer.improve_prompt_async",
                new_callable=AsyncMock,
            ) as run,
        ):
            await c.handle_improve_prompt(
                {"existing_prompt": "example", "improvement_requirements": "clarify"}
            )
            await asyncio.gather(*(job.task for job in c._direct_jobs.values()))
        resolve.assert_awaited_once()
        run.assert_awaited_once()
        call = run.await_args
        assert call is not None
        self.assertEqual(call.kwargs["organization_id"], "org")

    async def test_empty_connection_map_stop_requires_no_lookup(self):
        # An arbitrary local correlation on an idle socket does nothing.
        c = self.consumer
        c._resolve_org_for_stop = AsyncMock()
        await c.handle_stop_generate_prompt({"generation_id": "unused-local-id"})
        c._resolve_org_for_stop.assert_not_awaited()
        c.send_json.assert_not_awaited()

    async def test_unresolved_stop_withholds_every_cumulative_field(self):
        job = await self.start("improve")
        await self.consumer.handle_stop_improve_prompt({"improve_id": job.job_id})
        with self.assertRaises(asyncio.CancelledError):
            await job.task
        job.outcome = "stopped_unresolved"
        await self.manager.publish_terminal(job.outcome, prompt="Do not include")
        await self.manager.publish_terminal(job.outcome, prompt="Do not include")
        self.assertEqual(self.consumer.send_json.await_count, 2)
        self.assertEqual(
            self.consumer.send_json.await_args.args[0],
            {
                "type": "error",
                "code": "prompt_job_stopped",
                "message": "Prompt run stopped",
                "improve_id": job.job_id,
                "session_uuid": job.session_uuid,
                "status": "stopped",
            },
        )

    async def test_stop_after_reserved_done_cannot_cancel(self):
        job = await self.start("generate")
        job.outcome = "done"
        await self.consumer.handle_stop_generate_prompt({"generation_id": job.job_id})
        self.assertFalse(job.stop_requested)
        self.release.set()
        await job.task
