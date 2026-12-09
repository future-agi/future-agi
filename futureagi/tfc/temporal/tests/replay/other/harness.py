"""Record/replay helpers for the "other workflows" replay group (test-only code).

Recording runs on the OLD SDK (temporalio 1.21.1) against a local Temporal test server with deterministic stub
activities. Replay runs on the locked SDK with ``temporalio.worker.Replayer``. Histories are synthetic.

A case may be recorded in two variants:

* ``current``: the workflow module as it is in the tree (``workflow.patched`` returns True when not replaying);
* ``legacy``: the same module source with every ``workflow.patched(...)`` call forced to False, which is the
  command sequence a workflow started before the patch was introduced would have produced (no marker is written).
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import pathlib
import re
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

HISTORY_DIR = pathlib.Path(__file__).parent / "histories"


@dataclass
class Case:
    """One recordable scenario.

    ``workflow`` is (module, class name) so the legacy variant can re-load the module. ``activities`` are plain
    callables decorated with ``@activity.defn(name=...)``. ``drive`` is an optional ``async def drive(handle, env)``
    that sends signals/updates; when ``terminate`` is set the workflow is terminated after ``drive`` returns, which
    gives a representative mid-run history for long-running / continue-as-new types.
    """

    id: str
    workflow: tuple[str, str]
    args: list[Any] = field(default_factory=list)
    activities: list[Callable] = field(default_factory=list)
    children: list[tuple[str, str]] = field(default_factory=list)
    drive: Callable | None = None
    terminate: bool = False
    legacy: bool = False  # also record the pre-patch variant
    timeout_s: float = 60.0
    id_prefix: str = "replay-other"


def _load_module(modname: str, legacy: bool):
    if not legacy:
        return importlib.import_module(modname)
    real = importlib.import_module(modname)
    src = pathlib.Path(real.__file__).read_text()
    src, n = re.subn(r"\bworkflow\.patched\(", "_legacy_patched(", src)
    mod = types.ModuleType(modname + "__legacy")
    mod.__file__ = real.__file__
    mod.__package__ = real.__package__
    mod.__dict__["_legacy_patched"] = lambda _patch_id: False
    sys.modules[mod.__name__] = mod
    exec(compile(src, real.__file__, "exec"), mod.__dict__)
    mod.__dict__["_legacy_rewrites"] = n
    return mod


def resolve(case: Case, legacy: bool):
    mod = _load_module(case.workflow[0], legacy)
    wf = getattr(mod, case.workflow[1])
    kids = [getattr(_load_module(m, legacy), n) for m, n in case.children]
    return wf, kids


def all_cases() -> list[Case]:
    out: list[Case] = []
    pkg = pathlib.Path(__file__).parent
    for p in sorted(pkg.glob("cases_*.py")):
        mod = importlib.import_module(f"{__package__}.{p.stem}")
        out.extend(mod.CASES)
    ids = [c.id for c in out]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    return out


async def record_one(
    case: Case, legacy: bool, out_dir: pathlib.Path = HISTORY_DIR
) -> pathlib.Path:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import UnsandboxedWorkflowRunner, Worker

    wf_cls, kids = resolve(case, legacy)
    variant = "legacy" if legacy else "current"
    wid = f"{case.id}-{variant}"
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"q-{wid}"
        async with Worker(
            env.client,
            task_queue=queue,
            workflows=[wf_cls, *kids],
            activities=case.activities,
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            handle = (
                await env.client.start_workflow(
                    wf_cls.run, args=case.args, id=wid, task_queue=queue
                )
                if case.args
                else await env.client.start_workflow(
                    wf_cls.run, id=wid, task_queue=queue
                )
            )
            if case.drive:
                await case.drive(handle, env)
            if case.terminate:
                await handle.terminate("recording complete")
            else:
                await asyncio.wait_for(handle.result(), case.timeout_s)
            history = await handle.fetch_history()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{wid}.json"
    path.write_text(
        json.dumps(json.loads(history.to_json()), sort_keys=True, separators=(",", ":"))
        + "\n"
    )
    return path


def replay_workflow_classes() -> list[type]:
    seen: dict[str, type] = {}
    for case in all_cases():
        wf, kids = resolve(case, False)
        for c in [wf, *kids]:
            seen[c.__temporal_workflow_definition.name] = c
    return list(seen.values())
