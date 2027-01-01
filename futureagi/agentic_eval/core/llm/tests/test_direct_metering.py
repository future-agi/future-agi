"""Controlled direct calls: no provider, socket transport or tokenizer download."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from agentic_eval.core.llm import direct_metering as meter


def make_job(kind):
    return SimpleNamespace(
        kind=kind,
        job_id="test-job",
        calls=[],
        stop_requested=False,
        denied=False,
        outcome=None,
        partial_text=None,
    )


def chunk(text=None, final_usage=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=text),
                finish_reason="stop" if final_usage else None,
            )
        ],
        usage=final_usage,
    )


class TestDirectCallEvidence(IsolatedAsyncioTestCase):
    def setUp(self):
        self.payload = {
            "messages": [{"role": "user", "content": "input fixture"}],
            "model": "selected",
        }
        # Whitespace-free joined deltas count as one word, not one per delta.
        self.count = self.enterContext(
            patch.object(meter, "_count", side_effect=lambda text: len(text.split()))
        )
        self.enterContext(patch.object(meter, "_rates", return_value=(0.01, 0.02)))
        self.enterContext(patch.object(meter, "_actual", return_value=0.75))

    async def test_stop_at_penultimate_delta_keeps_prior_actual_and_closes(self):
        for kind in ("generate", "improve"):
            with self.subTest(kind=kind):
                job = make_job(kind)
                await meter.dispatch(
                    job,
                    self.payload,
                    AsyncMock(return_value=chunk(final_usage=object())),
                )
                closed = False

                async def stream(job=job):
                    nonlocal closed
                    try:
                        yield chunk("pre")
                        job.stop_requested = True
                        yield chunk(
                            "view"
                        )  # received, but must not be sent or lost in the estimate
                        self.fail("stream drained after stop")
                    finally:
                        closed = True

                send = AsyncMock()
                manager = SimpleNamespace(
                    **{f"send_{kind}_prompt_activity_message": send}
                )

                async def open_stream(job=job, **kwargs):
                    self.assertEqual(
                        job.calls[-1]["input_tokens"], 2
                    )  # snapshotted before dispatch
                    return stream()

                with self.assertRaises(asyncio.CancelledError):
                    await meter.dispatch(
                        job,
                        self.payload,
                        open_stream,
                        **self.payload,
                        consume=partial(meter.consume_stream, Mock(), manager, "final"),
                    )
                self.assertTrue(closed)
                self.assertEqual(
                    [f.kwargs["status"] for f in send.await_args_list],
                    ["started", "running"],
                )
                self.assertEqual(job.partial_text, "preview")
                self.assertEqual(
                    (job.partial_activity, job.partial_position), ("final", 1)
                )
                prior, current = job.calls
                self.assertEqual(
                    (prior["ordinal"], prior["actual_cost"], prior["estimated"]),
                    (1, 0.75, False),
                )
                self.assertEqual(
                    current,
                    {
                        "ordinal": 2,
                        "model": "selected",
                        "input_tokens": 2,
                        "output_tokens": 1,
                        "input_rate": 0.01,
                        "output_rate": 0.02,
                        "actual_cost": None,
                        "estimated": True,
                    },
                )
                self.count.assert_any_call(
                    json.dumps(
                        self.payload["messages"],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
                self.assertNotIn("input fixture", json.dumps(job.calls))
                self.assertNotIn("preview", json.dumps(job.calls))

                request = AsyncMock()
                with self.assertRaises(asyncio.CancelledError):
                    await meter.dispatch(job, self.payload, request)
                request.assert_not_awaited()
                self.assertEqual(len(job.calls), 2)

    async def test_actual_on_triggering_delta_wins_over_estimate(self):
        job = make_job("improve")

        async def stream():
            job.stop_requested = True
            yield chunk("last", final_usage=object())

        manager = SimpleNamespace(send_improve_prompt_activity_message=AsyncMock())
        with self.assertRaises(asyncio.CancelledError):
            await meter.dispatch(
                job,
                self.payload,
                AsyncMock(return_value=stream()),
                consume=partial(meter.consume_stream, Mock(), manager, "final"),
            )
        self.assertEqual(job.calls[0]["actual_cost"], 0.75)
        self.assertFalse(job.calls[0]["estimated"])
        self.assertIsNone(job.calls[0]["output_tokens"])

    async def test_idle_cancel_estimates_only_received_output_and_closes(self):
        job = make_job("generate")
        waiting, closed = asyncio.Event(), asyncio.Event()

        async def stream():
            try:
                yield chunk("received so far")
                waiting.set()
                await asyncio.Future()
            finally:
                closed.set()

        manager = SimpleNamespace(send_generate_prompt_activity_message=AsyncMock())
        task = asyncio.create_task(
            meter.dispatch(
                job,
                self.payload,
                AsyncMock(return_value=stream()),
                consume=partial(meter.consume_stream, Mock(), manager, "final"),
            )
        )
        await asyncio.wait_for(waiting.wait(), 1)
        job.stop_requested = True
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(closed.is_set())
        self.assertEqual(job.calls[0]["output_tokens"], 3)

    async def test_unavailable_evidence_is_not_replaced_with_zero(self):
        job = make_job("generate")

        async def stop():
            job.stop_requested = True
            raise asyncio.CancelledError

        with (
            patch.object(meter, "_rates", return_value=(None, None)),
            patch.object(meter, "_count", return_value=None),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await meter.dispatch(job, self.payload, stop)
        self.assertEqual(
            [
                job.calls[0][key]
                for key in (
                    "actual_cost",
                    "input_tokens",
                    "output_tokens",
                    "input_rate",
                    "output_rate",
                )
            ],
            [None] * 5,
        )

    async def test_filtered_stream_is_not_a_successful_stage(self):
        job = make_job("generate")

        async def stream():
            response = chunk("partial", final_usage=object())
            response.choices[0].finish_reason = "content_filter"
            yield response

        manager = SimpleNamespace(send_generate_prompt_activity_message=AsyncMock())
        with self.assertRaisesRegex(ValueError, "did not confirm completion"):
            await meter.dispatch(
                job,
                self.payload,
                AsyncMock(return_value=stream()),
                consume=partial(meter.consume_stream, Mock(), manager, "final"),
            )
        self.assertNotIn(
            "completed",
            [
                f.kwargs["status"]
                for f in manager.send_generate_prompt_activity_message.await_args_list
            ],
        )

    async def test_only_definitive_pre_inference_refusal_counts_as_zero(self):
        class Refused(Exception):
            status_code = 401

        job = make_job("generate")
        for err in [Refused(), TimeoutError()]:
            with self.assertRaises(type(err)):
                await meter.dispatch(job, self.payload, AsyncMock(side_effect=err))
        self.assertEqual([c["actual_cost"] for c in job.calls], [0, None])

    async def test_non_direct_call_is_transparent(self):
        response = object()
        result = await meter.dispatch(
            None, self.payload, AsyncMock(return_value=response)
        )
        self.assertIs(result, response)
        self.count.assert_not_called()

    def test_active_job_ignores_unconfigured_mock_manager(self):
        self.assertIsNone(meter.active_job(None))
        self.assertIsNone(meter.active_job(AsyncMock()))
        job = make_job("generate")
        self.assertIs(meter.active_job(SimpleNamespace(direct_job=job)), job)


class TestDirectProviderIntegration(IsolatedAsyncioTestCase):
    def test_existing_model_rates_and_final_usage_are_per_ordinal(self):
        model = "test-selected-model"
        usage = SimpleNamespace(prompt_tokens=23, completion_tokens=5)
        response = SimpleNamespace(usage=usage, _hidden_params={"response_cost": 1.7})
        with patch(
            "agentic_eval.core_evals.run_prompt.model_pricing.get_model_pricing",
            return_value={"input_per_1M_tokens": 1, "output_per_1M_tokens": 2},
        ) as rates:
            self.assertEqual(meter._rates(model), (0.000001, 0.000002))
            rates.assert_called_once_with(model, at=None)
        with patch(
            "agentic_eval.core_evals.fi_utils.token_count_helper.calculate_total_cost",
            return_value={"total_cost": 0.5, "pricing_source": "available_models"},
        ) as price:
            self.assertEqual(meter._actual(model, response), 0.5)
            price.assert_called_once_with(
                model, {"prompt_tokens": 23, "completion_tokens": 5}, platform=True
            )
            price.return_value = {"total_cost": 0.1, "pricing_source": "default"}
            self.assertEqual(meter._actual(model, response), 1.7)
            response._hidden_params.clear()
            self.assertEqual(meter._actual(model, response), 0.1)
        with patch(
            "agentic_eval.core_evals.run_prompt.model_pricing.get_model_pricing",
            return_value=None,
        ):
            self.assertEqual(meter._rates(model), (None, None))

    def test_actual_prices_cached_prompt_tokens_accurately(self):
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            calculate_total_cost,
        )

        model = "vertex_ai/gemini-3.8-flash"
        usage = SimpleNamespace(
            prompt_tokens=1000,
            completion_tokens=200,
            prompt_tokens_details=SimpleNamespace(cached_tokens=400),
        )
        response = SimpleNamespace(usage=usage)
        expected = calculate_total_cost(
            model,
            {
                "prompt_tokens": 1000,
                "completion_tokens": 200,
                "cache_read_input_tokens": 400,
            },
            platform=True,
        )["total_cost"]
        uncached = calculate_total_cost(
            model,
            {"prompt_tokens": 1000, "completion_tokens": 200},
            platform=True,
        )["total_cost"]

        actual = meter._actual(model, response)
        self.assertIsNotNone(actual)
        self.assertAlmostEqual(actual, expected)
        self.assertLess(actual, uncached)

    async def test_completed_stream_without_usage_fails_instead_of_unbilled_success(
        self,
    ):
        job = make_job("generate")
        payload = {
            "messages": [{"role": "user", "content": "input fixture"}],
            "model": "vertex_ai/gemini-3.8-flash",
        }

        async def stream():
            c = chunk("done", final_usage=None)
            c.choices[0].finish_reason = "stop"
            yield c

        manager = SimpleNamespace(send_generate_prompt_activity_message=AsyncMock())
        with (
            patch.object(meter, "_count", side_effect=lambda text: len(text.split())),
            patch.object(meter, "_rates", return_value=(0.01, 0.02)),
            self.assertRaisesRegex(ValueError, "did not report billable usage"),
        ):
            await meter.dispatch(
                job,
                payload,
                AsyncMock(return_value=stream()),
                consume=partial(meter.consume_stream, Mock(), manager, "final"),
            )
        self.assertNotIn(
            "completed",
            [
                f.kwargs["status"]
                for f in manager.send_generate_prompt_activity_message.await_args_list
            ],
        )

    async def test_a_finished_stream_returns_its_text_and_counts_its_usage(self):
        """A finished stream is one provider call and one priced row."""
        from agentic_eval.core.llm.llm import LLM
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            calculate_total_cost,
        )

        model = "gpt-4o-mini"
        tokens = {"prompt_tokens": 1_000_000, "completion_tokens": 200_000}
        usage = SimpleNamespace(total_tokens=1_200_000, **tokens)
        price = calculate_total_cost(model, tokens, platform=True)["total_cost"]
        self.assertGreater(price, 0)
        for kind, id_name in (
            ("generate", "generation_id"),
            ("improve", "improve_id"),
        ):
            with self.subTest(kind=kind):
                job = make_job(kind)

                async def stream(**kwargs):
                    if not kwargs.get("stream"):  # fallback after retries
                        return SimpleNamespace(
                            choices=[
                                SimpleNamespace(
                                    message=SimpleNamespace(content="fallback"),
                                    finish_reason="stop",
                                )
                            ],
                            usage=usage,
                        )

                    async def chunks():
                        yield chunk("first")
                        yield chunk(" and last", final_usage=usage)

                    return chunks()

                send = AsyncMock()
                with (
                    patch.object(LLM, "_init_client"),
                    patch.object(
                        LLM, "_requires_managed_transport", return_value=False
                    ),
                    patch.object(
                        LLM,
                        "_prepare_completion_payload",
                        return_value={"model": model, "messages": []},
                    ),
                    patch(
                        "agentic_eval.core.llm.llm.litellm.acompletion",
                        AsyncMock(side_effect=stream),
                    ) as provider,
                    patch("agentic_eval.core.llm.llm.RETRY_DELAY", 0),
                    patch.object(meter, "_count", side_effect=len),
                ):
                    llm = LLM(provider="test", model_name=model)
                    manager = SimpleNamespace(
                        direct_job=job,
                        **{f"send_{kind}_prompt_activity_message": send},
                    )
                    text = await llm._get_completion_content_async(
                        [],
                        streaming=True,
                        type=id_name,
                        uuid=job.job_id,
                        current_activity="final",
                        ws_manager=manager,
                    )
                self.assertEqual(text, "first and last")
                provider.assert_awaited_once()
                self.assertEqual(
                    [f.kwargs["status"] for f in send.await_args_list],
                    ["started", "running", "running", "completed"],
                )
                self.assertEqual(llm.token_usage, {"total_tokens": 1_200_000, **tokens})
                self.assertAlmostEqual(llm.cost["total_cost"], price)
                self.assertEqual([row["actual_cost"] for row in job.calls], [price])

    async def test_generate_and_improve_llm_calls_cannot_return_partial_success(self):
        from agentic_eval.core.llm.llm import LLM

        for kind, id_name, activity in (
            ("generate", "generation_id", "generate_initial_prompt"),
            ("improve", "improve_id", "generate_refined_prompt"),
        ):
            with self.subTest(kind=kind):
                job = make_job(kind)

                async def stream(job=job):
                    yield chunk("first")
                    job.stop_requested = True
                    yield chunk(" and triggering")
                    self.fail("late delta read")

                with (
                    patch.object(LLM, "_init_client"),
                    patch.object(
                        LLM, "_requires_managed_transport", return_value=False
                    ),
                    patch.object(
                        LLM,
                        "_prepare_completion_payload",
                        return_value={"model": "test", "messages": []},
                    ),
                    patch(
                        "agentic_eval.core.llm.llm.litellm.acompletion",
                        AsyncMock(return_value=stream()),
                    ) as provider,
                    patch.object(meter, "_rates", return_value=(1, 2)),
                    patch.object(meter, "_count", side_effect=len),
                ):
                    llm = LLM(provider="test", model_name="test")
                    manager = SimpleNamespace(
                        direct_job=job,
                        **{f"send_{kind}_prompt_activity_message": AsyncMock()},
                    )
                    with self.assertRaises(asyncio.CancelledError):
                        await llm._get_completion_content_async(
                            [],
                            streaming=True,
                            type=id_name,
                            uuid=job.job_id,
                            current_activity=activity,
                            ws_manager=manager,
                        )
                    self.assertEqual(
                        job.calls[0]["output_tokens"], len("first and triggering")
                    )
                    provider.assert_awaited_once()
