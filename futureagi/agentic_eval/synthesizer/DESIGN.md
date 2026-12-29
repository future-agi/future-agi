# Test-Data Synthesizer Architecture

## Goal
Provide a composable, provider-agnostic test-data synthesis primitive under
`futureagi/agentic_eval/synthesizer/` for generating structured evaluation rows
from pluggable sources and ordered evolution transforms.

## Output Contract
Every synthesized item is represented as a `SynthesisRow`:
- `input`: primary prompt or query text (`str`).
- `expected`: optional reference answer (`str | None`).
- `context`: ordered list of supporting context passages (`list[str]`).
- `metadata`: provenance dictionary (`dict[str, Any]`) capturing `source_type`,
  applied `evolutions`, `language`, and optional `persona`.
- `source`: fixed provenance marker (`"synthetic"`).

## Pipeline Flow
`SynthesisConfig` -> `SynthesisPipeline`:
1. Resolve a registered `BaseSynthesizer` by `config.source_type`.
2. Generate seed rows using the configured `SynthesizerLLMClient`.
3. Apply each registered `BaseEvolution` in `config.evolutions` order.
4. Optionally deduplicate rows by normalized `input` and cap to `config.count`.
5. Emit a `SynthesisResult` ready for dataset insertion.

## Dataset Integration
`dataset_integration.py` maps `SynthesisResult` rows into dataset row payloads
carrying `source="synthetic"` and `synthesis_metadata`, delegating persistence
to a pluggable `DatasetRowWriter` protocol so callers can integrate with
existing dataset storage without coupling the core package to ORM models.

## Model Integration
`SynthesizerLLMClient` defines a minimal `.generate(prompt, ...)` protocol.
`PlatformLLMClient` lazily wraps `agentic_eval.core.llm.llm` for production
model calls, while `CallableLLMClient` and `StaticLLMClient` enable fast,
deterministic offline unit testing.
