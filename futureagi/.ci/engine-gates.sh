#!/usr/bin/env bash
# The gate tests of Falcon chat and of the agent judge on one of the three loops:
#
#   bash .ci/engine-gates.sh python|python_v2|omega [pytest arguments]
#
# omega runs the real engine. It needs Node 26 and the built bundle:
#   (cd omega-engine && npm ci --ignore-scripts && node build.mjs)
# and OMEGA_ENGINE_NODE and OMEGA_ENGINE_BUNDLE, or `node` on the path. Without them it
# fails. The databases are those of the backend tests (docker-compose.test.yml).
set -euo pipefail
cd "$(dirname "$0")/.."
engine=${1:?usage: engine-gates.sh python|python_v2|omega [pytest arguments]}
shift
runtime=ee/agent_runtime/tests
falcon=ee/falcon_ai/tests
judge=ee/evals/llm/agent_evaluator/tests
mapfile -t files < <(grep -v '^#' "$runtime/gate_files.txt")
# The same rules in the form v2 has for them, and a judge without memory.
files+=("$runtime/test_gate_lists.py" "$falcon/test_gates_on_v2.py" "$falcon/test_judge_has_no_memory.py")
export AGENT_ENGINE_TEST=$engine
if [[ $engine == omega ]]; then
  # The tests of v2 itself, and every test that needs the real engine: Backend CI has
  # no engine and leaves those out (runtime-skips.json).
  export V2_TEST_ENGINE=omega OMEGA_ENGINE_REAL=1
  export OMEGA_ENGINE_NODE=${OMEGA_ENGINE_NODE:-$(command -v node || true)}
  export OMEGA_ENGINE_BUNDLE=${OMEGA_ENGINE_BUNDLE:-$PWD/omega-engine/dist/engine.mjs}
  files+=(
    "$falcon/test_v2_turn.py" "$falcon/test_v2_write_holds.py" "$falcon/test_v2_change_record.py"
    "$judge/test_second_look.py" "$judge/test_agent_loop_without_falcon.py"
    "$runtime/test_same_requests.py"
    ee/falcon_ai/memory/tests/test_recall.py
    ee/agent_bench/tests/test_judge.py ee/agent_bench/chat/tests/test_runs.py
  )
fi
exec python -m pytest -q -ra "${files[@]}" "$@"
