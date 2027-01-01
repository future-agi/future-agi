# Prompt Transformation Strategy Registry & Pipeline Runner

## Overview

`agentic_eval.redteam.strategies` provides a typed, composable library for registering
prompt transformation strategies and chaining them in bounded evaluation probe pipelines.

## Components

1. **Exceptions (`exceptions.py`)**
   - `StrategyError`: base class for all registry and pipeline errors.
   - `UnknownStrategyError`: raised when resolving an unregistered strategy name.
   - `DuplicateStrategyError`: raised on duplicate registration unless `replace=True`.
   - `StrategyConfigError`: raised for invalid step/pipeline configuration or invalid strategy output.
   - `PipelineLimitError`: raised when a pipeline exceeds `max_depth` or `max_variants`.

2. **Configuration (`config.py`)**
   - `StrategyStepConfig`: step `name` (non-empty string) and optional `config` dict (`extra="forbid"`).
   - `PipelineConfig`: ordered `steps`, `max_depth` (default `10`, range `1..50`), and `max_variants` (default `100`, range `1..1000`).

3. **Registry & Strategy Contract (`base.py`)**
   - `BaseStrategy`: abstract base class with `name`, `category`, `description`, and `transform(prompt: str, config: dict | None = None) -> str | list[str]`.
   - `STRATEGY_REGISTRY`, `register_strategy`, `get_strategy`, `list_strategies`.
   - `IdentityStrategy` (`name="identity"`, `category="smoke"`): built-in pass-through strategy for pipeline smoke checks.

4. **Pipeline Runner (`pipeline.py`)**
   - `StrategyPipeline`: validates step count against `max_depth`, resolves all strategies up front, and executes steps left-to-right across the current variant frontier.
   - Fan-out strategies returning `list[str]` expand the frontier while enforcing `max_variants` before appending, preventing unbounded memory growth.
