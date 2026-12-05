/*
  The one code story for RL access: the endpoint is
  https://api.futureagi.com/simulate/api/rl/v1/<env-slug>, called with
  X-API-Key and X-Secret-Key (platform PR #5154). Open Reward Standard (ORS)
  routes only — the ones that PR and #5556 add, nothing more.
*/
import { RL_SCALE, isBrowserRlEnv } from "./release";
import { envSlugOf } from "./rlRuns";
import { rlCallExampleOf } from "./rlBrowser";

export const RL_ROOT = "https://api.futureagi.com/simulate/api/rl/v1";

/**
 * An episode over plain HTTP, route by route. `format` is how the tools come
 * back (?format=ors|openai|anthropic|mcp on the tools listing, #5556).
 */
export const rlOrsExampleOf = (env, format = "ors", control = null) => {
  const slug = envSlugOf(env);
  return [
    "# RL trainer key: one key works on every RL environment in this workspace",
    `ROOT=${RL_ROOT}`,
    `ENV=${slug}`,
    'KEYS=(-H "X-API-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY")',
    "",
    "# Does the key work, and on what? No sandbox, no credits",
    'curl "${KEYS[@]}" "$ROOT/check_key?env_name=$ENV"',
    "",
    "# Open a session — the environment's name goes in X-Deployment",
    'curl -X POST "${KEYS[@]}" -H "X-Deployment: $ENV" $ROOT/create_session',
    '#   → the session id: SID, sent as X-Session-ID from here on',
    `SESSION=(-H "X-Deployment: $ENV" -H "X-Session-ID: $SID")`,
    "",
    "# Tag each attempt with a run name and a round: the run groups attempts, the round draws the learning curve",
    'TAG=(-H "X-Training-Run: my-first-run" -H "X-Training-Step: 1")',
    "",
    "# Train tasks only — a test task is refused",
    'curl -X POST "${KEYS[@]}" "${SESSION[@]}" $ROOT/$ENV/tasks -d \'{"split": "train"}\'',
    'curl -X POST "${KEYS[@]}" "${SESSION[@]}" "${TAG[@]}" $ROOT/create -d \'{"split": "train", "index": 0}\'',
    "",
    "# The tools, the first message, then act",
    `curl "\${KEYS[@]}" "\${SESSION[@]}" "$ROOT/$ENV/task_tools?format=${format}"`,
    'curl "${KEYS[@]}" "${SESSION[@]}" $ROOT/$ENV/prompt',
    `curl -X POST "\${KEYS[@]}" "\${SESSION[@]}" $ROOT/$ENV/call -d '${
      isBrowserRlEnv(env)
        ? rlCallExampleOf(control)
        : '{"name": "<tool>", "input": {}}'
    }'`,
    "#   → output.reward, output.finished",
    "",
    "# Close the session",
    'curl -X POST "${KEYS[@]}" "${SESSION[@]}" $ROOT/delete_session',
    `# At most ${RL_SCALE.limit} sessions live at once per organisation; a full organisation gets 429 with Retry-After`,
  ].join("\n");
};
