import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { parse } from 'yaml';

// In a merge group the registered journeys run on the paid runner only when
// the landed fork check answers blacksmith (every queued pull request comes
// from this repository). Any other answer, or none, fails one hosted job: no
// hosted journey run, no receipts, no passing skip. Other events keep the
// worker exactly as before.
const repo = fileURLToPath(new URL('../../', import.meta.url));
const read = file => readFileSync(path.join(repo, file), 'utf8');
const JOURNEYS = '.github/workflows/skills-e2e-journeys.yml';
const CALLER = '.github/workflows/e2e-ci.yml';
const HARNESS = '.github/workflows/e2e-harness-selftest.yml';
const RETARGET = '.github/workflows/retarget-proof.yml';
const WORKER_SCRIPT = 'e2e/scripts/skills-journey-worker.sh';
const FORK_CHECK = '.github/scripts/merge_group_forks.py';
const CHECKOUT = 'actions/checkout@11d5960a326750d5838078e36cf38b85af677262';
const PAID = 'blacksmith-8vcpu-ubuntu-2404';
const HOSTED = 'ubuntu-latest';
const UPSTREAM = 'future-agi/future-agi';
const POOL_IF = `\${{ !cancelled() && github.event_name == 'merge_group' && github.repository == '${UPSTREAM}' }}`;
// The worker condition before merge groups consulted the fork check.
const ORIGIN_IF = "github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository";
const STATUS = /\b(?:always|cancelled|success|failure)\(\)/;

const journeys = parse(read(JOURNEYS));
const pool = journeys.jobs['queue-pool'];
const hold = journeys.jobs['queue-hold'];
const worker = journeys.jobs.worker;

const inner = text => {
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
function evaluate(expression, ctx = {}) {
  for (const [, literal] of expression.matchAll(/'([^']*)'/g)) assert.equal(literal, literal.toLowerCase(), expression);
  const js = expression
    .replaceAll(' == ', ' === ').replaceAll(' != ', ' !== ')
    .replace(/\bneeds\.([\w]+(?:-[\w]+)+)\./g, "needs['$1'].");
  const fn = new Function('github', 'vars', 'needs', 'steps', 'inputs', 'cancelled', `return (${js});`);
  return fn(fold(ctx.github ?? {}), fold(ctx.vars ?? {}), fold(ctx.needs ?? {}), fold(ctx.steps ?? {}),
    fold(ctx.inputs ?? {}), ctx.cancelled ?? (() => false));
}
const EVENTS = ['merge_group', 'pull_request', 'push', 'workflow_dispatch', 'schedule'];
// A skipped queue-pool job has no output: GitHub gives '' for it.
const POOLS = ['', 'hosted', 'blacksmith', 'BLACKSMITH', 'unknown'];
const RESULTS = ['success', 'failure', 'skipped', 'cancelled'];
const SELECTIONS = ['[]', '["j3","063"]'];
const contexts = function* () {
  for (const event_name of EVENTS)
    for (const repository of [UPSTREAM, 'someone/future-agi'])
      for (const head of [repository, 'someone/fork'])
        for (const BACKEND_QUEUE_RUNNER of ['', 'hosted', 'blacksmith', 'blacksmith-overflow'])
          for (const value of POOLS)
            for (const result of RESULTS)
              for (const selected of SELECTIONS) {
                const event = event_name === 'pull_request' ? { pull_request: { head: { repo: { full_name: head } } } } : {};
                yield { github: { event_name, repository, event }, vars: { BACKEND_QUEUE_RUNNER },
                  inputs: { journeys: selected }, needs: { 'queue-pool': { result, outputs: { pool: value } } } };
              }
};
const eligible = ctx => ctx.needs['queue-pool'].result === 'success'
  && ctx.needs['queue-pool'].outputs.pool.toLowerCase() === 'blacksmith';

test('the journeys queue-pool job asks the landed fork check for every upstream merge group', () => {
  assert.ok(pool, 'queue-pool');
  // Whatever BACKEND_QUEUE_RUNNER says: the worker label is paid regardless of it.
  assert.equal(inner(pool.if), inner(POOL_IF));
  assert.doesNotMatch(JSON.stringify(pool), /BACKEND_QUEUE_RUNNER/);
  // A status function, not the implicit success(): this is a root job of a
  // called workflow, so it inherits the calling job's ancestors, and a
  // skipped ancestor of the calling job must not skip it.
  assert.match(pool.if, STATUS);
  for (const ctx of contexts())
    for (const cancelled of [false, true])
      assert.equal(evaluate(inner(pool.if), { ...ctx, cancelled: () => cancelled }),
        !cancelled && ctx.github.event_name === 'merge_group' && ctx.github.repository === UPSTREAM,
        `${cancelled}: ${JSON.stringify(ctx)}`);
  for (const [id, job] of Object.entries(journeys.jobs))
    if (job.needs === undefined) assert.match(String(job.if ?? ''), STATUS, id);
  assert.equal(pool['runs-on'], HOSTED);
  assert.equal(pool['timeout-minutes'], 5);
  assert.equal(pool.needs, undefined);
  assert.deepEqual(pool.permissions, { contents: 'read', 'pull-requests': 'read' });
  // The answer passes through unchanged; only an explicit blacksmith starts the worker.
  assert.deepEqual(pool.outputs, { pool: '${{ steps.pool.outputs.pool }}' });
  assert.equal(pool.steps.length, 2);
  const [checkout, check] = pool.steps;
  // The landed target branch, never the candidate: under HEADGREEN base_sha
  // can be an unlanded entry ahead, and head_sha is the candidate itself.
  assert.equal(checkout.uses, CHECKOUT);
  assert.deepEqual(checkout.with, {
    ref: '${{ github.event.merge_group.base_ref }}',
    'persist-credentials': false,
    'sparse-checkout': '.github/scripts',
  });
  assert.doesNotMatch(JSON.stringify(pool.steps), /base_sha|head_sha|github\.sha|secrets/);
  // A failed or slow step answers hosted (no blacksmith output) instead of failing the job.
  for (const step of [checkout, check]) {
    assert.equal(step.if, undefined, step.name ?? step.uses);
    assert.equal(step['continue-on-error'], true, step.name ?? step.uses);
    assert.equal(step['timeout-minutes'], 2, step.name ?? step.uses);
  }
  assert.equal(check.id, 'pool');
  assert.deepEqual(check.env, { GH_TOKEN: '${{ github.token }}' });
  assert.ok(check.run.includes(`python3 -I ${FORK_CHECK}\n`));
  // The script gives up (and answers hosted itself) before the step timeout,
  // with room for one last request; the steps fit inside the job timeout.
  const script = read(FORK_CHECK);
  const constant = name => Number(new RegExp(`^${name} = (\\d+)$`, 'm').exec(script)[1]);
  assert.ok(constant('DEADLINE') + constant('REQUEST_SECONDS') < check['timeout-minutes'] * 60);
  assert.ok(pool.steps.reduce((sum, step) => sum + step['timeout-minutes'], 0) <= pool['timeout-minutes']);
  // Once E2E CI has its own queue-pool job, both ask the same way (only the
  // job condition differs: that one follows the backend opt-in).
  const callerPool = parse(read(CALLER)).jobs['queue-pool'];
  if (callerPool)
    for (const key of ['runs-on', 'timeout-minutes', 'permissions', 'outputs', 'steps'])
      assert.deepEqual(pool[key], callerPool[key], key);
});

// Run the actual shell. The only Python script in this workspace is a local
// fixture; neither path needs a token.
test('a target branch without the fork check holds the selected journeys', () => {
  const [, check] = pool.steps;
  const dir = mkdtempSync(path.join(tmpdir(), 'journeys-pool-'));
  const output = path.join(dir, 'output');
  const execute = script => {
    writeFileSync(output, '');
    const result = spawnSync('bash', ['--noprofile', '--norc', '-eo', 'pipefail', '-c', script],
      { cwd: dir, encoding: 'utf8', env: { PATH: process.env.PATH, GITHUB_OUTPUT: output } });
    assert.equal(result.status, 0, result.stderr);
    return Object.fromEntries(readFileSync(output, 'utf8').trim().split('\n').filter(Boolean).map(line => line.split('=')));
  };
  const group = { github: { event_name: 'merge_group', repository: UPSTREAM, event: {} }, inputs: { journeys: SELECTIONS[1] } };
  const decide = outputs => {
    const ctx = { ...group, needs: { 'queue-pool': { result: 'success', outputs: { pool: outputs.pool ?? '' } } } };
    return { worker: evaluate(inner(worker.if), ctx), hold: evaluate(inner(hold.if), ctx) };
  };
  try {
    // No script on the target branch (also what a failed checkout leaves).
    const missing = execute(check.run);
    assert.deepEqual(missing, { pool: 'hosted' });
    assert.deepEqual(decide(missing), { worker: false, hold: true });
    mkdirSync(path.dirname(path.join(dir, FORK_CHECK)), { recursive: true });
    writeFileSync(path.join(dir, FORK_CHECK), "import os\nwith open(os.environ['GITHUB_OUTPUT'], 'a') as out:\n    print('pool=blacksmith', file=out)\n");
    const paid = execute(check.run);
    assert.deepEqual(paid, { pool: 'blacksmith' });
    assert.deepEqual(decide(paid), { worker: true, hold: false });
    // A failed script writes nothing.
    assert.deepEqual(decide({}), { worker: false, hold: true });
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('a merge group that selects journeys gets either the paid worker matrix or one failing hold, never a passing skip', () => {
  for (const job of [worker, hold]) {
    assert.equal(job.needs, 'queue-pool');
    assert.match(job.if, /^\$\{\{ !cancelled\(\) && /);
  }
  assert.equal(hold['runs-on'], HOSTED);
  assert.equal(hold.strategy, undefined);
  assert.deepEqual(hold.permissions, {});
  assert.equal(hold.steps.length, 1);
  const [step] = hold.steps;
  assert.equal(step.uses, undefined);
  assert.equal(step.if, undefined);
  assert.equal(hold['continue-on-error'] ?? false, false);
  assert.equal(step['continue-on-error'] ?? false, false);
  // Tells the operator what to do: split the fork pull request out, or requeue.
  assert.match(step.run, /::error\b/);
  assert.match(step.run, /fork pull request/);
  assert.match(step.run, /split the group/);
  assert.match(step.run, /requeue/);
  assert.match(step.run, /\n *exit 1\s*$/);
  // The caller calls this workflow only when journeys are selected, and its
  // receipts job (hence E2E Tests Pass) requires this call to succeed.
  const caller = parse(read(CALLER)).jobs;
  assert.match(caller['skills-journeys'].if, /needs\.changes\.outputs\.journeys != '\[\]'/);
  assert.match(caller['skills-receipts'].steps[0].run, /else \."skills-journeys"\.result == "success" end/);
  assert.ok([].concat(caller['e2e-tests'].needs).includes('skills-receipts'));
  for (const ctx of contexts()) {
    const { event_name, repository, event } = ctx.github;
    const isGroup = event_name === 'merge_group';
    const selected = ctx.inputs.journeys !== '[]';
    const sameRepo = event_name !== 'pull_request' || event.pull_request.head.repo.full_name === repository;
    for (const cancelled of [false, true]) {
      const run = { ...ctx, cancelled: () => cancelled };
      const runs = evaluate(inner(worker.if), run);
      const holds = evaluate(inner(hold.if), run);
      assert.equal(runs, !cancelled && sameRepo && (!isGroup || eligible(ctx)), JSON.stringify(run));
      assert.equal(holds, !cancelled && isGroup && selected && !eligible(ctx), JSON.stringify(run));
      // Never both; a selected, uncancelled merge group always gets one of them.
      assert.ok(!(runs && holds));
      if (isGroup && selected && !cancelled) assert.ok(runs || holds, JSON.stringify(run));
      // Unchanged outside merge groups, whatever queue-pool reports.
      if (!isGroup) {
        assert.equal(holds, false);
        assert.equal(runs, !cancelled && evaluate(ORIGIN_IF, run), JSON.stringify(run));
      }
    }
  }
});

test('the worker keeps its paid label: it starts only where that label is allowed', () => {
  assert.equal(worker['runs-on'], PAID);
  assert.equal(worker.env.RUNNER_LABEL, PAID);
  assert.deepEqual(worker.permissions, { contents: 'read' });
  assert.equal(worker['timeout-minutes'], 185);
  assert.equal(worker.strategy.matrix.journey, '${{ fromJSON(inputs.journeys) }}');
  // The worker's own identity check still accepts exactly the paid label.
  const identity = /\$\{RUNNER_LABEL:-\} =~ (\S+) /.exec(read(WORKER_SCRIPT));
  assert.equal(identity?.[1], '^blacksmith-[0-9]+vcpu-ubuntu-[0-9]{4}$');
  const accepted = new RegExp(identity[1]);
  assert.ok(accepted.test(PAID));
  assert.ok(!accepted.test(HOSTED));
});

test('the calling job grants the pool job its pull request read, on the job only', () => {
  const caller = parse(read(CALLER));
  assert.equal(caller.permissions['pull-requests'], undefined);
  const [[id, job], ...others] = Object.entries(caller.jobs).filter(([, item]) => item.uses === `./${JOURNEYS}`);
  assert.deepEqual(others, []);
  assert.equal(id, 'skills-journeys');
  // A called job asking for more than its caller grants fails the whole run at startup.
  const asked = {};
  for (const scopes of [journeys.permissions, ...Object.values(journeys.jobs).map(item => item.permissions)])
    for (const [scope, level] of Object.entries(scopes ?? {})) if (asked[scope] !== 'write') asked[scope] = level;
  assert.deepEqual(asked, { contents: 'read', 'pull-requests': 'read' });
  assert.deepEqual(job.permissions, asked);
  // The grant is checked down the whole call chain: every job calling E2E CI
  // must grant it too, or that workflow fails at startup on every trigger.
  const workflows = readdirSync(path.join(repo, '.github/workflows'))
    .filter(name => /\.ya?ml$/.test(name) && read(`.github/workflows/${name}`).includes(CALLER));
  const callers = [];
  for (const name of workflows) {
    const workflow = parse(read(`.github/workflows/${name}`));
    for (const [jobId, item] of Object.entries(workflow?.jobs ?? {})) {
      if (item.uses !== `./${CALLER}`) continue;
      callers.push(`${name}/${jobId}`);
      const granted = item.permissions ?? workflow.permissions;
      assert.equal(granted?.['pull-requests'], 'read', `${name}/${jobId}`);
      // Not widened for every job of that workflow.
      assert.equal(workflow.permissions?.['pull-requests'], undefined, name);
    }
  }
  assert.deepEqual(callers, ['retarget-proof.yml/retarget-e2e']);
});

test('changes to the journeys runner choice re-run this test', () => {
  const harness = parse(read(HARNESS));
  for (const trigger of ['pull_request', 'push'])
    for (const file of [JOURNEYS, FORK_CHECK, CALLER, RETARGET, 'e2e/**'])
      assert.ok(harness.on[trigger].paths.includes(file), `${trigger}: ${file}`);
});
