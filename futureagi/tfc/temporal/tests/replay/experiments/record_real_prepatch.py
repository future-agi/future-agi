"""Record carried-variant histories from the REAL pre-patch module (test-only).

Usage (script, not -m; needs django.setup first):

    DJANGO_SETTINGS_MODULE=tfc.settings.test PYTHONPATH=<futureagi> \\
        <old venv>/bin/python record_real_prepatch.py <prepatch_workflows.py> <out_dir>

<prepatch_workflows.py> is tfc/temporal/experiments/workflows.py as it was in
the parent of the commit that added "carried-variant-status-v1". It is loaded
from a scratch path and is never committed as product code. Its Process* classes
replace the current ones for recording; the histories are then replayed on the
current module by the normal test.
"""

import asyncio
import dataclasses
import importlib.util
import sys
from pathlib import Path

import django

django.setup()

import exp_replay_harness as h  # noqa: E402

SCENARIOS = (
    "prompt_v2_zero_rows_plain",
    "prompt_v2_zero_rows_carried",
    "prompt_v2_native_rows",
    "prompt_v2_rows_evals",
    "agent_terminal_all_carried",
    "agent_terminal_with_rows",
    "agent_native_graph_rows",
    "agent_rows_evals_failed_graph",
)
SUFFIX = "__realprepatch"


def main(module_path, out):
    spec = importlib.util.spec_from_file_location(
        "prepatch_experiments_workflows", module_path
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    src = Path(module_path).read_text()
    assert "carried-variant-status-v1" not in src, "not the pre-patch module"
    old = {
        c.__name__: c
        for c in vars(mod).values()
        if hasattr(c, "__temporal_workflow_definition")
    }
    h.workflow_classes = lambda: [old.get(c.__name__, c) for c in _current()]
    scenarios = [
        dataclasses.replace(s, name=s.name + SUFFIX, neutral=frozenset())
        for s in h.build_scenarios()
        if s.name in SCENARIOS
    ]
    assert len(scenarios) == len(SCENARIOS)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)

    async def run():
        from temporalio.testing import WorkflowEnvironment

        async with await WorkflowEnvironment.start_local() as env:
            for sc in scenarios:
                names = await h.record_scenario(env, sc, out)
                print("recorded", sc.name, names, flush=True)

    asyncio.run(run())


_orig = h.workflow_classes


def _current():
    return _orig()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
