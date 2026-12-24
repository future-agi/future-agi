"""LLM client protocol and adapters for test-data synthesis."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, Protocol, runtime_checkable

from agentic_eval.synthesizer.exceptions import SynthesisGenerationError


@runtime_checkable
class SynthesizerLLMClient(Protocol):
    """Minimal text-generation interface required by synthesizers and evolutions."""

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
    ) -> str:
        """Generate a completion string for the given prompt."""
        ...


class CallableLLMClient:
    """Adapter wrapping a callable ``(prompt, system_prompt, temperature) -> str``."""

    def __init__(
        self,
        fn: Callable[..., str],
    ) -> None:
        self._fn = fn

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
    ) -> str:
        try:
            return str(
                self._fn(
                    prompt,
                    system_prompt=system_prompt,
                    temperature=temperature,
                )
            )
        except SynthesisGenerationError:
            raise
        except Exception as exc:
            raise SynthesisGenerationError(f"LLM generation failed: {exc}") from exc


class StaticLLMClient:
    """Deterministic LLM client returning queued responses for offline tests."""

    def __init__(self, responses: Sequence[str]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
    ) -> str:
        self.calls.append(
            {
                "prompt": prompt,
                "system_prompt": system_prompt,
                "temperature": temperature,
            }
        )
        if not self._responses:
            raise SynthesisGenerationError("StaticLLMClient has no remaining responses")
        return self._responses.pop(0)


class PlatformLLMClient:
    """Wrapper delegating synthesizer calls to the platform LLM client."""

    def __init__(
        self,
        *,
        model: str,
        provider: str | None = None,
        temperature: float = 0.7,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.model = model
        self.provider = provider
        self.default_temperature = temperature
        self._client_factory = client_factory

    def _build_client(self, *, temperature: float) -> Any:
        kwargs: dict[str, Any] = {
            "model_name": self.model,
            "temperature": temperature,
        }
        if self.provider is not None:
            kwargs["provider"] = self.provider
        if self._client_factory is not None:
            return self._client_factory(**kwargs)
        from agentic_eval.core.llm.llm import LLM

        return LLM(**kwargs)

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
    ) -> str:
        messages: list[dict[str, str]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        temp = self.default_temperature if temperature is None else temperature
        try:
            client = self._build_client(temperature=temp)
            provider = self.provider or getattr(client, "provider", "")
            response = client.call_llm(prompt=messages, provider=provider)
            if isinstance(response, str):
                return response
            if isinstance(response, dict):
                content = response.get("content") or response.get("text")
                if isinstance(content, str):
                    return content
            return str(response)
        except SynthesisGenerationError:
            raise
        except Exception as exc:
            raise SynthesisGenerationError(
                f"Platform LLM generation failed: {exc}"
            ) from exc
