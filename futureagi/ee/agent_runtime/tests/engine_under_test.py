"""The gate tests of the chat and of the judge on another loop.

    AGENT_ENGINE_TEST=python|python_v2|omega python -m pytest <gate files>

The gate tests were written for the loop in ``AgentLoop.run``. The conftest files of
both test folders import the fixture and the hooks below, so that the same tests run
on the v2 host as well, with the Python loop or with the real engine. Without the
variable, and with ``python``, nothing here does anything.

``omega`` needs Node 26 and the bundle: ``OMEGA_ENGINE_NODE`` and
``OMEGA_ENGINE_BUNDLE``, or ``node`` on the path and ``omega-engine/dist/engine.mjs``.
Without them it fails; it never passes for nothing. A run that the Python loop had to
finish fails its test too: it says nothing about the engine.

Which files are gates stands in ``gate_files.txt``. ``.ci/engine-gates.sh`` runs them.
"""

from __future__ import annotations

import asyncio
import inspect
import os
import shutil
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import wraps
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from ee.agent_runtime.tests.python_only import OPEN_FAULTS, PYTHON_ONLY

ENGINE = os.environ.get("AGENT_ENGINE_TEST") or "python"
# For tests of v2 itself: they run on the v2 host when the gates run on the old loop.
V2_ENGINE = "python_v2" if ENGINE == "python" else ENGINE
FUTUREAGI = Path(__file__).parents[3]
GATE_FILES = tuple(
    line
    for line in Path(__file__)
    .with_name("gate_files.txt")
    .read_text(encoding="utf-8")
    .splitlines()
    if line and not line.startswith("#")
)

if ENGINE not in ("python", "python_v2", "omega"):
    raise pytest.UsageError(
        f"AGENT_ENGINE_TEST={ENGINE!r}: use python, python_v2 or omega"
    )

# The stub reads of the gate tests. A v2 run takes a tool without a mark for a
# change (``tool_effects.py``) and would ask before each of them.
_STUB_READS = (
    "fetch_trace",
    "get_dataset_rows",
    "get_trace_span",
    "list_projects",
    "mcp_connector_read",
    "read_trace",
)


_NOBODY = "00000000-0000-4000-8000-00000000e221"


# ── The switch ────────────────────────────────────────────────────────────────


def _has_a_database(request) -> bool:
    return bool({"db", "transactional_db"} & {*request.fixturenames}) or (
        request.node.get_closest_marker("django_db") is not None
    )


@pytest.fixture(autouse=True)
def tools_without_a_database(request, monkeypatch):
    """The thread of a tool may still hold the connection of an earlier test. It asks it
    before each tool, and in a test without a database that fails the tool."""
    if not _has_a_database(request):
        monkeypatch.setattr("channels.db.close_old_connections", lambda: None)


@pytest.fixture(autouse=True)
def no_custom_models_without_a_database(request, monkeypatch):
    """On an install without managed models, as the tests are one, a judge looks for a
    custom model with the name of a managed one."""
    if not _has_a_database(request):
        from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator

        monkeypatch.setattr(AgentEvaluator, "_saved_custom_model", lambda *args: None)


@pytest.fixture(autouse=True)
def no_mark_around_inputs(request, monkeypatch):
    """A v2 judge finds another random mark around its inputs in every run. Tests read
    the tags and compare requests, so they go without, unless they are about the mark."""
    if "random_mark" not in request.fixturenames:
        monkeypatch.setattr(
            "ee.evals.llm.agent_evaluator.inputs_v2.new_mark", lambda texts: ""
        )


@pytest.fixture
def random_mark():
    """For a test of the mark itself."""


@pytest.fixture(autouse=True)
def agent_engine_under_test(request, monkeypatch, settings):
    """Every ``AgentLoop`` of the test runs on ``AGENT_ENGINE_TEST``."""
    if ENGINE == "python":
        yield
        return

    from ee.agent_runtime import omega_driver
    from ee.agent_runtime.contracts import EngineChoice
    from ee.agent_runtime.tool_effects import NATIVE_EFFECTS
    from ee.evals.llm.agent_evaluator.evaluator import AgentEvaluator
    from ee.falcon_ai.agent import AgentLoop

    # The consumer and the evaluator ask the settings, other callers nobody.
    settings.AGENT_ENGINE_CHAT = settings.AGENT_ENGINE_EVAL = ENGINE
    settings.AGENT_ENGINE_ORGS = ""
    choice = EngineChoice(name=ENGINE, reason="setting")
    monkeypatch.setattr(AgentLoop, "engine_choice", choice)
    choose = AgentEvaluator._choose_engine

    def for_any_organization(evaluator, kwargs):
        # Without one a judge stays on the old loop, and most of the tests name none.
        organization = evaluator.organization_id or _NOBODY
        with patch.object(evaluator, "organization_id", organization):
            return choose(evaluator, kwargs)

    monkeypatch.setattr(AgentEvaluator, "_choose_engine", for_any_organization)
    if ENGINE == "omega":
        start_real_engine(settings)
    # Only the gate files are written for the old loop. What a test of v2 leaves open, it
    # leaves open on purpose.
    is_gate = request.node.nodeid.partition("::")[0] in GATE_FILES
    for name in _STUB_READS if is_gate else ():
        monkeypatch.setitem(NATIVE_EFFECTS, name, "read")

    runs: Counter[tuple[str, str | None]] = Counter()
    drive, run_v2 = omega_driver.drive_with_takeover, AgentLoop._run_v2

    async def counted(host, choice, record=None):
        record = {} if record is None else record
        try:
            return await drive(host, choice, record)
        finally:
            takeover = record.get("takeover") or {}
            runs[choice.name, takeover.get("code")] += 1

    async def on_old_fakes(loop, *args, **kwargs):
        with _old_fakes(loop):
            return await run_v2(loop, *args, **kwargs)

    monkeypatch.setattr(omega_driver, "drive_with_takeover", counted)
    if is_gate:
        monkeypatch.setattr(AgentLoop, "_run_v2", on_old_fakes)
    yield
    for (name, code), number in runs.items():
        request.node.user_properties.append(("engine_run", [name, code, number]))
    lost = {code for _, code in runs if code}
    assert not lost, f"the engine was lost, Python finished the run: {lost}"


def start_real_engine(settings) -> None:
    """The real engine, up before the first run: on a busy machine its first start
    takes longer than a run waits for it."""
    from ee.agent_runtime import process
    from ee.agent_runtime.contracts import EngineFault

    settings.OMEGA_ENGINE_NODE = (
        os.environ.get("OMEGA_ENGINE_NODE") or shutil.which("node") or ""
    )
    settings.OMEGA_ENGINE_BUNDLE = os.environ.get("OMEGA_ENGINE_BUNDLE") or str(
        FUTUREAGI / "omega-engine" / "dist" / "engine.mjs"
    )
    assert process.engine_files(), (
        f"no engine: node={settings.OMEGA_ENGINE_NODE!r}, "
        f"bundle={settings.OMEGA_ENGINE_BUNDLE!r}"
    )

    async def connect():
        until = time.monotonic() + 60
        while True:
            try:
                connection = await process.get_process("run").connect(
                    time.monotonic() + 2
                )
            except EngineFault:
                if time.monotonic() > until:
                    raise
                await asyncio.sleep(0.5)
            else:
                return connection.close()

    if not start_real_engine.done:
        asyncio.run(connect())
        start_real_engine.done = True


start_real_engine.done = False


# ── Fakes that were written for the old loop ──────────────────────────────────


@contextmanager
def _old_fakes(loop: Any) -> Iterator[None]:
    """Let the v2 host use the fakes of a gate test for one run.

    Only what a fake says nothing about is filled in: a session that is not one of
    our support, the output limit of the model, the form of a call without tools, and
    the place where a tool leaves its data for the result store.
    """
    from ee.falcon_ai.llm_client import FalconLLMClient

    context, client = loop.tool_context, loop.llm_client
    with ExitStack() as stack:
        if getattr(context, "support_session", None) is None:
            context.support_session = False
        if not hasattr(client, "max_tokens"):
            client.max_tokens = 16_384
        upstream = FalconLLMClient.__dict__["stream_completion"]
        if not _knows(upstream, "tool_choice"):
            stack.enter_context(
                patch.object(
                    FalconLLMClient, "stream_completion", _without_tools(upstream, 2)
                )
            )
        for name in ("stream_completion", "stream_with_retry"):
            stream = getattr(client, name, None)
            if stream is not None and not _knows(stream, "tool_choice"):
                stack.enter_context(
                    patch.object(client, name, _without_tools(stream, 1))
                )
        dispatch = loop._dispatch_builtin_tool
        if not _knows(dispatch, "capture"):
            stack.enter_context(
                patch.object(
                    loop,
                    "_dispatch_builtin_tool",
                    lambda *args, capture=None, **kwargs: dispatch(*args, **kwargs),
                )
            )
        yield


def _knows(function: Any, argument: str) -> bool:
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(p.name == argument or p.kind is p.VAR_KEYWORD for p in parameters)


def _without_tools(stream: Any, position: int) -> Any:
    """The old loop makes a tool-free call by leaving the tools out. The v2 host sends
    them and forbids their use, so a fake of the old form gets the old form."""

    @wraps(stream)
    async def call(*args, tool_choice=None, **kwargs):
        if tool_choice == "none":
            args = tuple(None if n == position else a for n, a in enumerate(args))
            kwargs.update({"tools": None} if "tools" in kwargs else {})
        async for chunk in stream(*args, **kwargs):
            yield chunk

    return call


# ── What does not run on v2, and what the run says at its end ─────────────────


def _listed(nodeid: str, tests: dict[str, Any]) -> str | None:
    """The entry for a test: one of its cases, or all of them."""
    names = (nodeid, nodeid.partition("[")[0])
    return next((name for name in names if name in tests), None)


def leave_out_old_rules(config, items):
    """On v2 the tests of ``python_only.py`` are left out. Not skipped: a gate has no
    skips, and the run says at its end what was left out."""
    if ENGINE == "python":
        return
    out = {i for i in items if _listed(i.nodeid, {**PYTHON_ONLY, **OPEN_FAULTS})}
    if out:
        config.hook.pytest_deselected(items=list(out))
        items[:] = [item for item in items if item not in out]


pytest_collection_modifyitems = leave_out_old_rules


def pytest_terminal_summary(terminalreporter):
    """How many runs of each file the loop under test really made."""
    if ENGINE == "python" or hasattr(terminalreporter, "_engine_runs_shown"):
        return  # both folders may have loaded this hook
    terminalreporter._engine_runs_shown = True
    runs: Counter[str] = Counter()
    lost: Counter[str] = Counter()
    for reports in terminalreporter.stats.values():
        for report in reports:
            if getattr(report, "when", None) != "teardown":
                continue
            file = report.nodeid.partition("::")[0].rsplit("/", 1)[-1]
            for key, value in report.user_properties:
                if key == "engine_run":
                    runs[file] += value[2]
                    lost[file] += value[2] if value[1] else 0
    terminalreporter.section(f"runs on {ENGINE}")
    for file, number in sorted(runs.items()):
        terminalreporter.write_line(f"{number:5} {file}, lost: {lost[file]}")
    total = f"{sum(runs.values())} runs, {sum(lost.values())} lost to Python"
    terminalreporter.write_line(total)
    for test, fault in OPEN_FAULTS.items():
        if test.partition("::")[0] in GATE_FILES:
            terminalreporter.write_line(f"OPEN FAULT, not run: {test}: {fault}")
