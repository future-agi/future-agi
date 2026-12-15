import assert from 'node:assert/strict';

export const OFF_POOL = 'blacksmith-4vcpu-ubuntu-2404';
export const HOSTED = 'ubuntu-24.04';
export const UPSTREAM = 'future-agi/future-agi';
// The opt-in as the queue-pool job's if reads it: !cancelled() first, so a
// skipped ancestor of the calling job (backend-queue-ci's route) cannot skip it.
export const OPT_IN = `\${{ !cancelled() && github.event_name == 'merge_group' && github.repository == '${UPSTREAM}' && vars.BACKEND_QUEUE_RUNNER == 'blacksmith' }}`;
// What every moved job's runs-on reads: queue-pool's answer (no output when it skipped).
export const POOL = "(needs.queue-pool.outputs.pool == 'blacksmith')";
// Step settings (credentials, caches) key on the same answer: true when hosted.
export const STEP_HOSTED = "needs.queue-pool.outputs.pool != 'blacksmith'";
export const STEP_PAID = "needs.queue-pool.outputs.pool == 'blacksmith'";
// Overflow also needs queue-pool's answer, so a fork in the candidate keeps
// every shard hosted whichever switch value is set.
export const SELECTION = "(github.event_name == 'merge_group' && github.repository == 'future-agi/future-agi' && "
  + "((vars.BACKEND_QUEUE_RUNNER == 'blacksmith' && needs.queue-pool.outputs.pool == 'blacksmith') || "
  + "(vars.BACKEND_QUEUE_RUNNER == 'blacksmith-overflow' && needs.shard-runner.outputs.runner == 'blacksmith' "
  + "&& needs.queue-pool.outputs.pool == 'blacksmith')))";

export const inner = text => {
  const match = /^\$\{\{ ([\s\S]*) \}\}$/.exec(text);
  assert.ok(match, text);
  return match[1];
};
// GitHub expressions use the same && / || value semantics as JavaScript for
// these operands; identifiers with a hyphen need bracket access. GitHub
// compares strings ignoring case: every literal in these expressions is lower
// case (checked here), so folding the context to lower case models that.
const fold = value => typeof value === 'string' ? value.toLowerCase()
  : value && typeof value === 'object' ? Object.fromEntries(Object.entries(value).map(([key, item]) => [key, fold(item)]))
    : value;
export function evaluate(expression, ctx = {}) {
  for (const [, literal] of expression.matchAll(/'([^']*)'/g)) assert.equal(literal, literal.toLowerCase(), expression);
  const js = expression
    .replaceAll(' == ', ' === ').replaceAll(' != ', ' !== ')
    .replace(/\bneeds\.([\w]+(?:-[\w]+)+)\./g, "needs['$1'].")
    .replaceAll('steps.off-pool-guard.', "steps['off-pool-guard'].");
  const fn = new Function('github', 'vars', 'needs', 'runner', 'steps', 'cancelled', 'always', 'fromJSON', `return (${js});`);
  // always() is never false, so a condition that calls it is evaluated as written.
  return fn(fold(ctx.github ?? {}), fold(ctx.vars ?? {}), fold(ctx.needs ?? {}), fold(ctx.runner ?? {}), fold(ctx.steps ?? {}),
    ctx.cancelled ?? (() => false), () => true, (text) => JSON.parse(text));
}
const SWITCH_VALUES = ['', 'hosted', 'blacksmith', 'blacksmith-overflow', 'blacksmith-4vcpu', 'true', 'off',
  'Blacksmith', 'BLACKSMITH-OVERFLOW', 'HOSTED'];
// The queue-pool job runs, and so can answer, only under the opt-in.
export const optedIn = ({ github, vars }) => github.event_name === 'merge_group' && github.repository === UPSTREAM
  && vars.BACKEND_QUEUE_RUNNER.toLowerCase() === 'blacksmith';
export const contexts = function* () {
  for (const event_name of ['merge_group', 'pull_request', 'push', 'workflow_dispatch', 'schedule'])
    for (const repository of [UPSTREAM, 'someone/future-agi'])
      for (const BACKEND_QUEUE_RUNNER of SWITCH_VALUES)
        for (const runner of ['', 'hosted', 'blacksmith', 'unknown']) {
          const base = { github: { event_name, repository }, vars: { BACKEND_QUEUE_RUNNER } };
          for (const pool of optedIn(base) ? ['', 'hosted', 'blacksmith'] : [''])
            yield { ...base, needs: { 'shard-runner': { outputs: { runner } }, 'queue-pool': { outputs: { pool } } } };
        }
};
export const poolSaysPaid = ({ needs }) => needs['queue-pool'].outputs.pool.toLowerCase() === 'blacksmith';
export const wantsOffPool = ctx => {
  const { github, vars, needs } = ctx;
  const choice = vars.BACKEND_QUEUE_RUNNER.toLowerCase();
  return github.event_name === 'merge_group' && github.repository === UPSTREAM
    && ((choice === 'blacksmith' && poolSaysPaid(ctx))
      || (choice === 'blacksmith-overflow' && needs['shard-runner'].outputs.runner.toLowerCase() === 'blacksmith'
        && poolSaysPaid(ctx)));
};
