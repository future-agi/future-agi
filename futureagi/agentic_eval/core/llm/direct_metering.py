"""Ephemeral evidence for the runner's locked direct-prompt stop settlement."""

import asyncio
import inspect
import json
import math

import structlog

logger = structlog.get_logger(__name__)


def active_job(manager):
    job = getattr(manager, "direct_job", None)
    return job if getattr(job, "kind", None) in ("generate", "improve") else None


def check_live(job):
    if job is not None and (job.stop_requested or job.denied or job.outcome):
        # Agent stages and provider retry loops catch Exception. A partial
        # response is never a successful stage or a reason to try a fallback.
        raise asyncio.CancelledError


_KNOWN_MODEL_PREFIXES = frozenset(
    {
        "vertex_ai",
        "openai",
        "anthropic",
        "groq",
        "xai",
        "bedrock",
        "openrouter",
        "google",
    }
)


def _strip_known_prefixes(model_name: str) -> str:
    cleaned = model_name.strip().lower()
    while "/" in cleaned:
        prefix, rest = cleaned.split("/", 1)
        if prefix in _KNOWN_MODEL_PREFIXES and rest:
            cleaned = rest
        else:
            break
    return cleaned


def _split_provider_prefix(model_name: str) -> tuple[str | None, str]:
    cleaned = model_name.strip().lower()
    if "/" in cleaned:
        prefix, rest = cleaned.split("/", 1)
        if prefix in _KNOWN_MODEL_PREFIXES and rest:
            return prefix, rest
    return None, cleaned


def _pricing_signature(model_name: str) -> tuple[object, ...] | None:
    try:
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            platform_model_pricing,
        )

        pricing = platform_model_pricing(model_name)
        if not isinstance(pricing, dict):
            return None
        return (
            pricing.get("input_per_1M_tokens"),
            pricing.get("output_per_1M_tokens"),
            pricing.get("cached_input_per_1M_tokens"),
            pricing.get("cache_read_per_1M_tokens"),
            pricing.get("cache_creation_per_1M_tokens"),
            pricing.get("input_per_image", pricing.get("image_input_per_image")),
        )
    except (ImportError, KeyError, TypeError, ValueError, ArithmeticError):
        return None


def models_match(requested: str, served: str | None) -> bool:
    """Return True when ``served`` identifies the exact same model and rate as ``requested``.

    Allows omitting a matching provider prefix (e.g.,
    ``vertex_ai/gemini-3.8-flash`` -> ``gemini-3.8-flash``) or a numeric/date
    snapshot suffix ONLY when no conflicting provider prefix is present AND the
    catalog pricing rates match identically (rejecting cross-provider swaps like
    ``vertex_ai/`` -> ``openrouter/`` and differently priced snapshots such as
    ``gpt-4o-2024-05-13``).

    LiteLLM puts ``openrouter/`` in front of the vendor's own model name, and
    responses report the name without it. So a request for
    ``openrouter/<vendor>/<model>`` also accepts ``<vendor>/<model>`` with the
    same vendor, under the same suffix and price rules.
    """
    if not isinstance(served, str) or not served.strip():
        return True
    req_raw = (requested or "").strip().lower()
    srv_raw = served.strip().lower()
    if not req_raw or req_raw == srv_raw:
        return True

    req_prefix, req_rest = _split_provider_prefix(req_raw)
    srv_prefix, srv_rest = _split_provider_prefix(srv_raw)

    # Reject any conflicting explicit provider prefix (e.g., vertex_ai vs openrouter).
    if srv_prefix is not None and srv_prefix != req_prefix:
        inner_prefix, inner_rest = _split_provider_prefix(req_rest)
        if req_prefix != "openrouter" or srv_prefix != inner_prefix:
            return False
        # Same vendor behind OpenRouter: compare without the outer prefix. A
        # dated name can have its own OpenRouter price, which the vendor's
        # entries lack (gpt-4o-2024-05-13), so that price must be equal too.
        router_price = _pricing_signature(f"openrouter/{srv_raw}")
        if router_price != _pricing_signature(requested):
            return False
        req_prefix, req_rest = inner_prefix, inner_rest

    same_base = req_rest == srv_rest
    if not same_base:
        req_leaf = _strip_known_prefixes(req_raw)
        srv_leaf = _strip_known_prefixes(srv_raw) if srv_prefix is None else srv_rest
        if srv_prefix is None and req_leaf == srv_leaf:
            same_base = True
        elif srv_prefix is None and srv_leaf.startswith(f"{req_leaf}-"):
            suffix = srv_leaf[len(req_leaf) + 1 :]
            if suffix and all(ch.isdigit() or ch == "-" for ch in suffix):
                same_base = True
        elif srv_prefix == req_prefix and srv_rest.startswith(f"{req_rest}-"):
            suffix = srv_rest[len(req_rest) + 1 :]
            if suffix and all(ch.isdigit() or ch == "-" for ch in suffix):
                same_base = True

    if not same_base:
        return False

    # Any non-identical model name must have available, identical catalog pricing rates.
    req_price = _pricing_signature(requested)
    srv_price = _pricing_signature(served)
    if req_price is None or srv_price is None:
        return False
    return req_price == srv_price


def _provider_response_model(response) -> str | None:
    """The model name the provider sent, when LiteLLM kept it apart.

    LiteLLM writes the requested name to ``model`` on every stream chunk. The
    provider's own name is in ``_hidden_params``, and the usage chunk omits it.
    """
    hidden = getattr(response, "_hidden_params", None)
    name = hidden.get("provider_response_model") if isinstance(hidden, dict) else None
    return (name.strip() or None) if isinstance(name, str) else None


def _response_models(response) -> list[str]:
    """Every model name ``response`` reports, the provider's own name first."""
    names = []
    for name in (_provider_response_model(response), getattr(response, "model", None)):
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names


def has_unresolved_call(job) -> bool:
    """True when a direct job already recorded an attempt with unknown cost."""
    return job is not None and any(
        call.get("actual_cost") is None for call in job.calls
    )


def _count(text):
    try:
        from ee.usage.utils.usage_entries import count_text_tokens

        return count_text_tokens(text)
    except Exception:
        logger.exception("direct_prompt_usage_evidence_unavailable")
        return None


def _rates(model):
    try:
        from agentic_eval.core_evals.run_prompt.model_pricing import (
            platform_model_pricing,
        )

        pricing = platform_model_pricing(model)
        if pricing is None:
            return None, None
        rates = (pricing["input_per_1M_tokens"], pricing["output_per_1M_tokens"])
        if not all(math.isfinite(rate) and rate >= 0 for rate in rates):
            return None, None
        return rates[0] / 1_000_000, rates[1] / 1_000_000
    except (KeyError, TypeError, ValueError, ArithmeticError):
        # Missing evidence is not a pricing failure to retry at the provider.
        return None, None


def _actual(model, response):
    """Price final usage for this ordinal, never the LLM's running totals."""
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    try:
        from agentic_eval.core_evals.fi_utils.token_count_helper import (
            billable_count,
            cached_prompt_tokens,
            calculate_total_cost,
        )

        prompt_tokens = getattr(usage, "prompt_tokens", None)
        completion_tokens = getattr(usage, "completion_tokens", None)
        if (
            type(prompt_tokens) is not int
            or prompt_tokens < 0
            or type(completion_tokens) is not int
            or completion_tokens < 0
        ):
            return None
        tokens: dict[str, int] = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
        }
        cache_read = min(cached_prompt_tokens(usage), prompt_tokens)
        cache_create = int(
            billable_count(getattr(usage, "cache_creation_input_tokens", 0))
        )
        if cache_read:
            tokens["cache_read_input_tokens"] = cache_read
        if cache_create:
            tokens["cache_creation_input_tokens"] = cache_create
        catalog = calculate_total_cost(model, tokens, platform=True)
        cost = catalog["total_cost"]
        if catalog["pricing_source"] == "default":
            # A *finished* call with provider usage: as in LLM._record_call, the
            # cost the provider reported goes before a default price.
            # The interrupted estimate never uses this fallback price.
            reported = (getattr(response, "_hidden_params", None) or {}).get(
                "response_cost"
            )
            if reported is not None and reported > 0:
                cost = reported
        return cost if cost is not None and math.isfinite(cost) and cost >= 0 else None
    except Exception:
        logger.exception("direct_prompt_usage_evidence_unavailable")
        return None


class DirectCall:
    def __init__(self, job, payload):
        check_live(job)
        self.job = job
        self.has_usage = False
        self.served_model: str | None = None
        self.model_substituted = False
        self._matched_models: set[str] = set()  # One price lookup per name.
        self.parts = []  # Never copied into log configuration.
        model = payload["model"]
        input_rate, output_rate = _rates(model)
        try:
            input_tokens = _count(
                json.dumps(
                    payload["messages"], ensure_ascii=False, separators=(",", ":")
                )
            )
        except (TypeError, ValueError):
            input_tokens = None
        self.row = {
            "ordinal": len(job.calls) + 1,
            "model": model,
            "input_rate": input_rate,
            "output_rate": output_rate,
            "input_tokens": input_tokens,
            "output_tokens": None,
            "actual_cost": None,
            "estimated": False,
        }
        job.calls.append(self.row)

    def observe_models(self, response):
        """Record which model answered. A mismatch is kept for the whole call."""
        if self.model_substituted:
            return
        names = _response_models(response)
        for name in names:
            if name in self._matched_models:
                continue
            if not models_match(self.row["model"], name):
                self.served_model = name
                self.model_substituted = True
                return
            self._matched_models.add(name)
        # A chunk without the provider's own name does not replace one that had it.
        if names and (self.served_model is None or _provider_response_model(response)):
            self.served_model = names[0]

    def reject_substitution(self):
        if self.model_substituted:
            raise ValueError(
                f"Prompt provider substituted model {self.served_model!r} "
                f"for requested {self.row['model']!r}"
            )

    def observe_usage(self, response):
        self.observe_models(response)
        if getattr(response, "usage", None) is not None:
            self.has_usage = True
            pricing_model = (
                self.served_model
                if self.model_substituted and self.served_model
                else self.row["model"]
            )
            self.row["actual_cost"] = _actual(pricing_model, response)

    def interrupt(self):
        if self.job.stop_requested:
            joined = "".join(self.parts)
            self.job.partial_text = joined
            if not self.has_usage:
                self.row.update(estimated=True, output_tokens=_count(joined))


async def dispatch(job, payload, request, /, *args, consume=None, **kwargs):
    if job is None:
        return await request(*args, **kwargs)
    call = DirectCall(job, payload)
    try:
        try:
            response = await request(*args, **kwargs)
        except Exception as exc:
            # A rejected credential never reached inference. Leave timeouts,
            # disconnects and other ambiguous attempts unknown, not zero.
            if getattr(exc, "status_code", None) in (401, 403):
                call.row["actual_cost"] = 0
            raise
        if consume is not None:
            return await consume(call, response)
        call.observe_usage(response)
        check_live(job)
        call.reject_substitution()
        choice = response.choices[0] if getattr(response, "choices", None) else None
        if getattr(choice, "finish_reason", None) != "stop":
            raise ValueError("Prompt provider did not confirm completion")
        if call.row["actual_cost"] is None:
            raise ValueError("Prompt provider did not report billable usage")
        return response
    except asyncio.CancelledError:
        call.interrupt()
        raise


async def consume_stream(llm, manager, activity, call, stream):
    job = call.job
    send = (
        manager.send_improve_prompt_activity_message
        if job.kind == "improve"
        else manager.send_generate_prompt_activity_message
    )
    pos = last_text_pos = 0
    usage_chunk = finish_reason = None
    try:
        check_live(job)
        await send(job.job_id, activity, status="started")
        check_live(job)
        async for chunk in stream:
            # Before the chunk's text is kept or sent.
            call.observe_models(chunk)
            call.reject_substitution()
            if getattr(chunk, "usage", None) is not None:
                usage_chunk = chunk
                call.observe_usage(chunk)
            choice = chunk.choices[0] if chunk.choices else None
            finish_reason = getattr(choice, "finish_reason", None) or finish_reason
            delta = getattr(choice, "delta", None)
            text = getattr(delta, "content", None)
            if text:
                call.parts.append(text)
                last_text_pos = pos
                job.partial_activity, job.partial_position = activity, pos
            check_live(job)
            if text:
                await send(
                    job.job_id, activity, status="running", chunk=text, chunk_pos=pos
                )
                check_live(job)
            pos += 1
        if finish_reason != "stop":
            raise ValueError("Prompt provider did not confirm completion")
        if not call.has_usage or call.row["actual_cost"] is None:
            raise ValueError("Prompt provider did not report billable usage")
        if usage_chunk is not None:
            llm._record_call(usage_chunk, cost_response=None)
        # Stage only the position. The manager releases this activity with
        # the settled prompt, followed by the runner's terminal frame.
        check_live(job)
        await send(job.job_id, activity, status="completed", chunk_pos=last_text_pos)
        check_live(job)
        return "".join(call.parts)
    finally:
        close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
        if close is not None:
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            finally:
                check_live(job)
