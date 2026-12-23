"""Standalone generation sources for test-data synthesis."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
SYNTHETIC_ROW_SOURCE = "synthetic"
DEFAULT_LANGUAGE = "en"
DEFAULT_CHUNK_SIZE = 1000
DEFAULT_TURNS = 4
MAX_COUNT = 500
MAX_TURNS = 20


class SynthesisSourceError(ValueError):
    """Raised when a synthesis source configuration or LLM payload is invalid."""


@runtime_checkable
class SourceLLMClient(Protocol):
    """Minimal text-generation protocol accepted by synthesis sources."""

    def generate(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        temperature: float | None = None,
    ) -> str:
        """Generate a text completion for ``prompt``."""
        ...


@dataclass
class SynthesizedRow:
    """Single synthesized evaluation row."""

    input: str
    expected: str | None = None
    context: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    source: str = SYNTHETIC_ROW_SOURCE

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return {
            "input": self.input,
            "expected": self.expected,
            "context": list(self.context),
            "metadata": dict(self.metadata),
            "source": self.source,
        }


def load_prompt_template(filename: str) -> str:
    """Load a prompt template from ``prompts/``."""
    path = (PROMPTS_DIR / filename).resolve()
    if path.parent != PROMPTS_DIR.resolve() or not path.is_file():
        raise SynthesisSourceError(f"Unknown prompt template {filename!r}.")
    return path.read_text(encoding="utf-8")


def build_system_prompt(
    *,
    persona: str | None = None,
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """Build a system prompt injecting optional persona and language instructions."""
    parts = [
        "You generate structured evaluation test data.",
        f"Always respond in language '{language}' using strict JSON only.",
    ]
    cleaned_persona = (persona or "").strip()
    if cleaned_persona:
        parts.insert(0, f"Adopt this persona consistently: {cleaned_persona}")
    return " ".join(parts)


def chunk_text(text: str, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> list[str]:
    """Split ``text`` into bounded non-empty chunks without external dependencies."""
    if chunk_size < 1:
        raise SynthesisSourceError("chunk_size must be >= 1.")
    cleaned = text.strip()
    if not cleaned:
        return []
    chunks: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(start + chunk_size, length)
        if end < length:
            split_at = cleaned.rfind(" ", start, end)
            if split_at > start:
                end = split_at
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        start = end if end > start else start + chunk_size
    return chunks


def _validate_count(count: int) -> int:
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise SynthesisSourceError("count must be a positive integer.")
    if count > MAX_COUNT:
        raise SynthesisSourceError(f"count must be <= {MAX_COUNT}.")
    return count


def _resolve_language(config: Mapping[str, Any]) -> str:
    raw = config.get("language", DEFAULT_LANGUAGE)
    if not isinstance(raw, str) or not raw.strip():
        raise SynthesisSourceError("language must be a non-empty string.")
    return raw.strip()


def _resolve_persona(config: Mapping[str, Any]) -> str | None:
    raw = config.get("persona")
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise SynthesisSourceError("persona must be a string when provided.")
    cleaned = raw.strip()
    return cleaned or None


def _resolve_temperature(config: Mapping[str, Any]) -> float | None:
    raw = config.get("temperature")
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise SynthesisSourceError("temperature must be a float when provided.")
    return float(raw)


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return text


def _parse_json_items(raw: str) -> list[dict[str, Any]]:
    cleaned = _strip_code_fence(raw)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise SynthesisSourceError(f"LLM returned invalid JSON: {exc}") from exc
    if isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        parsed = parsed["items"]
    if not isinstance(parsed, list):
        raise SynthesisSourceError("Expected a JSON array of synthesized items.")
    items: list[dict[str, Any]] = []
    for entry in parsed:
        if not isinstance(entry, dict):
            raise SynthesisSourceError("Each synthesized JSON item must be an object.")
        inp = entry.get("input")
        if not isinstance(inp, str) or not inp.strip():
            raise SynthesisSourceError("Each synthesized item needs a non-empty input.")
        exp = entry.get("expected")
        if exp is not None and not isinstance(exp, str):
            raise SynthesisSourceError("Synthesized expected field must be a string.")
        items.append({"input": inp.strip(), "expected": exp.strip() if exp else None})
    return items


class BaseSynthesisSource(ABC):
    """Abstract base class for test-data synthesis generation sources."""

    name: str = ""
    prompt_filename: str = ""

    def __init__(self, llm_client: SourceLLMClient | None = None) -> None:
        self._llm_client = llm_client

    def _require_client(self, config: Mapping[str, Any]) -> SourceLLMClient:
        client = config.get("llm_client", self._llm_client)
        if client is None or not hasattr(client, "generate"):
            raise SynthesisSourceError(
                f"Source {self.name!r} requires an llm_client with generate()."
            )
        return client

    def _load_template(self) -> str:
        return load_prompt_template(self.prompt_filename)

    @abstractmethod
    def generate(
        self,
        config: Mapping[str, Any],
        count: int,
    ) -> list[SynthesizedRow]:
        """Generate up to ``count`` synthesized rows for ``config``."""


class SynthFromDocs(BaseSynthesisSource):
    """Chunk documents (or KB-fetched text) and synthesize grounded Q/A pairs."""

    name = "from_docs"
    prompt_filename = "from_docs.txt"

    def generate(
        self,
        config: Mapping[str, Any],
        count: int,
    ) -> list[SynthesizedRow]:
        target_count = _validate_count(count)
        client = self._require_client(config)
        language = _resolve_language(config)
        persona = _resolve_persona(config)
        temperature = _resolve_temperature(config)
        chunk_size = config.get("chunk_size", DEFAULT_CHUNK_SIZE)
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int):
            raise SynthesisSourceError("chunk_size must be an integer.")

        docs = self._resolve_documents(config)
        chunks: list[tuple[str, str]] = []
        for doc_id, text in docs:
            for chunk in chunk_text(text, chunk_size=chunk_size):
                chunks.append((doc_id, chunk))
        if not chunks:
            raise SynthesisSourceError("SynthFromDocs requires non-empty documents.")

        template = self._load_template()
        system_prompt = build_system_prompt(persona=persona, language=language)
        rows: list[SynthesizedRow] = []
        per_chunk = max(1, (target_count + len(chunks) - 1) // len(chunks))

        for chunk_index, (doc_id, chunk) in enumerate(chunks):
            remaining = target_count - len(rows)
            if remaining <= 0:
                break
            ask_count = min(per_chunk, remaining)
            prompt = template.format(
                language=language,
                count=ask_count,
                chunk=chunk,
            )
            raw = client.generate(
                prompt,
                system_prompt=system_prompt,
                temperature=temperature,
            )
            for item in _parse_json_items(raw)[:remaining]:
                rows.append(
                    SynthesizedRow(
                        input=item["input"],
                        expected=item["expected"],
                        context=[chunk],
                        metadata={
                            "generator": self.name,
                            "document_id": doc_id,
                            "chunk_index": chunk_index,
                            "language": language,
                            "persona": persona,
                        },
                    )
                )
        return rows[:target_count]

    def _resolve_documents(self, config: Mapping[str, Any]) -> list[tuple[str, str]]:
        raw_docs = config.get("documents")
        kb_loader: Callable[[Any], Sequence[Any]] | None = config.get("kb_loader")
        if raw_docs is None and kb_loader is not None:
            raw_docs = kb_loader(config.get("kb_id"))
        if not isinstance(raw_docs, (list, tuple)) or not raw_docs:
            raise SynthesisSourceError(
                "SynthFromDocs requires a non-empty 'documents' list or 'kb_loader'."
            )
        resolved: list[tuple[str, str]] = []
        for idx, doc in enumerate(raw_docs):
            if isinstance(doc, str):
                resolved.append((f"doc-{idx}", doc))
            elif isinstance(doc, Mapping) and isinstance(doc.get("content"), str):
                doc_id = str(doc.get("id") or f"doc-{idx}")
                resolved.append((doc_id, doc["content"]))
            else:
                raise SynthesisSourceError(
                    "Each document must be a string or mapping with a 'content' string."
                )
        return resolved


class SynthFromContexts(BaseSynthesisSource):
    """Synthesize queries and expected answers from caller-supplied contexts."""

    name = "from_contexts"
    prompt_filename = "from_contexts.txt"

    def generate(
        self,
        config: Mapping[str, Any],
        count: int,
    ) -> list[SynthesizedRow]:
        target_count = _validate_count(count)
        client = self._require_client(config)
        language = _resolve_language(config)
        persona = _resolve_persona(config)
        temperature = _resolve_temperature(config)

        raw_contexts = config.get("contexts")
        if not isinstance(raw_contexts, (list, tuple)) or not raw_contexts:
            raise SynthesisSourceError(
                "SynthFromContexts requires a non-empty 'contexts' list."
            )
        contexts = [c.strip() for c in raw_contexts if isinstance(c, str) and c.strip()]
        if not contexts:
            raise SynthesisSourceError("contexts must contain non-empty strings.")

        template = self._load_template()
        system_prompt = build_system_prompt(persona=persona, language=language)
        rows: list[SynthesizedRow] = []
        per_context = max(1, (target_count + len(contexts) - 1) // len(contexts))

        for ctx_index, context in enumerate(contexts):
            remaining = target_count - len(rows)
            if remaining <= 0:
                break
            ask_count = min(per_context, remaining)
            prompt = template.format(
                language=language,
                count=ask_count,
                context=context,
            )
            raw = client.generate(
                prompt,
                system_prompt=system_prompt,
                temperature=temperature,
            )
            for item in _parse_json_items(raw)[:remaining]:
                rows.append(
                    SynthesizedRow(
                        input=item["input"],
                        expected=item["expected"],
                        context=[context],
                        metadata={
                            "generator": self.name,
                            "context_index": ctx_index,
                            "language": language,
                            "persona": persona,
                        },
                    )
                )
        return rows[:target_count]


class SynthFromScratch(BaseSynthesisSource):
    """Synthesize questions and expected answers directly from a topic."""

    name = "from_scratch"
    prompt_filename = "from_scratch.txt"

    def generate(
        self,
        config: Mapping[str, Any],
        count: int,
    ) -> list[SynthesizedRow]:
        target_count = _validate_count(count)
        client = self._require_client(config)
        language = _resolve_language(config)
        persona = _resolve_persona(config)
        temperature = _resolve_temperature(config)

        topic = config.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            raise SynthesisSourceError(
                "SynthFromScratch requires a non-empty 'topic' string."
            )
        cleaned_topic = topic.strip()

        prompt = self._load_template().format(
            topic=cleaned_topic,
            language=language,
            count=target_count,
        )
        system_prompt = build_system_prompt(persona=persona, language=language)
        raw = client.generate(
            prompt,
            system_prompt=system_prompt,
            temperature=temperature,
        )
        rows: list[SynthesizedRow] = []
        for item in _parse_json_items(raw)[:target_count]:
            rows.append(
                SynthesizedRow(
                    input=item["input"],
                    expected=item["expected"],
                    context=[],
                    metadata={
                        "generator": self.name,
                        "topic": cleaned_topic,
                        "language": language,
                        "persona": persona,
                    },
                )
            )
        return rows


class SynthFromGoldens(BaseSynthesisSource):
    """Synthesize evolved variations starting from existing golden rows."""

    name = "from_goldens"
    prompt_filename = "from_goldens.txt"

    def generate(
        self,
        config: Mapping[str, Any],
        count: int,
    ) -> list[SynthesizedRow]:
        target_count = _validate_count(count)
        client = self._require_client(config)
        language = _resolve_language(config)
        persona = _resolve_persona(config)
        temperature = _resolve_temperature(config)
        evolution = str(config.get("evolution") or "paraphrase").strip() or "paraphrase"

        goldens = config.get("goldens")
        if not isinstance(goldens, (list, tuple)) or not goldens:
            raise SynthesisSourceError(
                "SynthFromGoldens requires a non-empty 'goldens' list."
            )

        template = self._load_template()
        system_prompt = build_system_prompt(persona=persona, language=language)
        rows: list[SynthesizedRow] = []
        per_golden = max(1, (target_count + len(goldens) - 1) // len(goldens))

        for golden_index, golden in enumerate(goldens):
            remaining = target_count - len(rows)
            if remaining <= 0:
                break
            g_input, g_expected, g_context = self._extract_golden(golden)
            ask_count = min(per_golden, remaining)
            prompt = template.format(
                language=language,
                evolution=evolution,
                count=ask_count,
                golden_input=g_input,
                golden_expected=g_expected or "",
            )
            raw = client.generate(
                prompt,
                system_prompt=system_prompt,
                temperature=temperature,
            )
            for item in _parse_json_items(raw)[:remaining]:
                rows.append(
                    SynthesizedRow(
                        input=item["input"],
                        expected=item["expected"],
                        context=list(g_context),
                        metadata={
                            "generator": self.name,
                            "evolution": evolution,
                            "golden_index": golden_index,
                            "language": language,
                            "persona": persona,
                        },
                    )
                )
        return rows[:target_count]

    def _extract_golden(self, golden: Any) -> tuple[str, str | None, list[str]]:
        if isinstance(golden, SynthesizedRow):
            return golden.input, golden.expected, list(golden.context)
        if isinstance(golden, Mapping):
            inp = golden.get("input")
            if not isinstance(inp, str) or not inp.strip():
                raise SynthesisSourceError("Each golden must have a non-empty 'input'.")
            exp = golden.get("expected")
            if exp is not None and not isinstance(exp, str):
                raise SynthesisSourceError("Golden 'expected' must be a string.")
            ctx = golden.get("context") or []
            if not isinstance(ctx, list) or not all(isinstance(c, str) for c in ctx):
                raise SynthesisSourceError("Golden 'context' must be a list of strs.")
            return inp.strip(), exp.strip() if exp else None, list(ctx)
        raise SynthesisSourceError(
            "Each golden must be a mapping or SynthesizedRow instance."
        )


class SynthConversationalMultiturn(BaseSynthesisSource):
    """Synthesize multi-turn dialogues preserving persona consistency across turns."""

    name = "conversational_multiturn"
    prompt_filename = "conversational.txt"

    def generate(
        self,
        config: Mapping[str, Any],
        count: int,
    ) -> list[SynthesizedRow]:
        target_count = _validate_count(count)
        client = self._require_client(config)
        language = _resolve_language(config)
        persona = _resolve_persona(config)
        temperature = _resolve_temperature(config)

        topic = config.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            raise SynthesisSourceError(
                "SynthConversationalMultiturn requires a non-empty 'topic' string."
            )
        turns = config.get("turns", DEFAULT_TURNS)
        if isinstance(turns, bool) or not isinstance(turns, int) or turns < 2:
            raise SynthesisSourceError("turns must be an integer >= 2.")
        if turns > MAX_TURNS:
            raise SynthesisSourceError(f"turns must be <= {MAX_TURNS}.")

        cleaned_topic = topic.strip()
        persona_label = persona or "helpful customer"
        template = self._load_template()
        system_prompt = build_system_prompt(persona=persona_label, language=language)
        rows: list[SynthesizedRow] = []

        for dialogue_index in range(target_count):
            prompt = template.format(
                topic=cleaned_topic,
                persona=persona_label,
                language=language,
                turns=turns,
            )
            raw = client.generate(
                prompt,
                system_prompt=system_prompt,
                temperature=temperature,
            )
            dialogue = self._parse_dialogue(raw)
            transcript = "\n".join(
                f"{turn['role']}: {turn['content']}" for turn in dialogue["turns"]
            )
            rows.append(
                SynthesizedRow(
                    input=transcript,
                    expected=dialogue["expected"],
                    context=[],
                    metadata={
                        "generator": self.name,
                        "topic": cleaned_topic,
                        "persona": persona_label,
                        "language": language,
                        "dialogue_index": dialogue_index,
                        "turn_count": len(dialogue["turns"]),
                        "turns": dialogue["turns"],
                    },
                )
            )
        return rows

    def _parse_dialogue(self, raw: str) -> dict[str, Any]:
        cleaned = _strip_code_fence(raw)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise SynthesisSourceError(f"LLM returned invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict) or not isinstance(parsed.get("turns"), list):
            raise SynthesisSourceError("Dialogue JSON must contain a 'turns' array.")
        turns: list[dict[str, str]] = []
        for entry in parsed["turns"]:
            if not isinstance(entry, dict):
                raise SynthesisSourceError("Each dialogue turn must be an object.")
            role = entry.get("role")
            content = entry.get("content")
            if role not in ("user", "assistant"):
                raise SynthesisSourceError("Dialogue turn role must be user/assistant.")
            if not isinstance(content, str) or not content.strip():
                raise SynthesisSourceError("Dialogue turn content must be non-empty.")
            turns.append({"role": role, "content": content.strip()})
        if len(turns) < 2:
            raise SynthesisSourceError("Dialogue must include at least 2 turns.")
        expected = parsed.get("expected")
        if expected is not None and not isinstance(expected, str):
            raise SynthesisSourceError("Dialogue 'expected' must be a string.")
        return {
            "turns": turns,
            "expected": expected.strip() if expected else None,
        }


SOURCE_CLASSES: dict[str, type[BaseSynthesisSource]] = {
    SynthFromDocs.name: SynthFromDocs,
    SynthFromContexts.name: SynthFromContexts,
    SynthFromScratch.name: SynthFromScratch,
    SynthFromGoldens.name: SynthFromGoldens,
    SynthConversationalMultiturn.name: SynthConversationalMultiturn,
}


def get_synthesis_source(
    name: str,
    *,
    llm_client: SourceLLMClient | None = None,
) -> BaseSynthesisSource:
    """Instantiate a registered synthesis source by name."""
    source_cls = SOURCE_CLASSES.get(name)
    if source_cls is None:
        raise SynthesisSourceError(f"Unknown synthesis source {name!r}.")
    return source_cls(llm_client=llm_client)


def list_synthesis_sources() -> list[str]:
    """Return sorted registered synthesis source names."""
    return sorted(SOURCE_CLASSES)
