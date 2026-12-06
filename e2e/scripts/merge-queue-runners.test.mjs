import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { parse } from 'yaml';
import {
  contexts, evaluate, HOSTED, inner, OFF_POOL, OPT_IN, optedIn, POOL, poolSaysPaid, SELECTION, STEP_HOSTED, STEP_PAID,
  UPSTREAM, wantsOffPool,
} from './queue-runner-test-helpers.mjs';

const root = new URL('../../', import.meta.url);
const read = file => readFileSync(new URL(file, root), 'utf8');
const workflowFile = name => `.github/workflows/${name}.yml`;
// Each of these has its own opt-in queue-pool job. The queue wrapper reads the
// answer of the backend-ci it calls. skills-e2e-journeys, called from E2E CI,
// has its own queue-pool too, run for every upstream merge group whatever the
// opt-in says (its worker's paid label does not follow the switch); see the
// journeys test below.
const POOL_WORKFLOWS = ['backend-ci', 'e2e-ci', 'python-types'];
const WORKFLOWS = ['backend-queue-ci', ...POOL_WORKFLOWS, 'skills-e2e-journeys'];
// The wrapper's only moved job reads the called workflow's output, not a job of its own.
const WRAPPER_POOL = "(needs.backend.outputs.pool == 'blacksmith')";
const CHECKOUT = 'actions/checkout@11d5960a326750d5838078e36cf38b85af677262';
const FORK_CHECK = '.github/scripts/merge_group_forks.py';
const FORK_CHECK_TEST = '.github/scripts/test_merge_group_forks.py';
// The registered Skills journeys worker's only label.
const JOURNEYS_PAID = 'blacksmith-8vcpu-ubuntu-2404';
// The journeys' queue-pool asks for every upstream merge group, opt-in or not.
const JOURNEYS_POOL_IF = `\${{ !cancelled() && github.event_name == 'merge_group' && github.repository == '${UPSTREAM}' }}`;
const needsOf = job => (job.needs === undefined ? [] : [].concat(job.needs));
// Jobs that may run on the paid pool, by workflow.
const MOVED = {
  'backend-queue-ci': ['backend-tests'],
  'backend-ci': ['policy-self-test', 'changes', 'update-safety', 'plan', 'test', 'saml-multiworker', 'agentic-eval',
    'slim-smoke', 'code-executor-base-pin', 'collection', 'terminal-parity', 'backend-tests'],
  'e2e-ci': ['changes', 'skill-packages', 'application-wheels', 'lock-wheels', 'skills-receipts', 'report', 'db-reuse',
    'e2e-tests'],
  'python-types': ['changes', 'mypy-baseline', 'python-types-pass'],
};
// Kept on their hosted label, with the reason. Both private ones resolve
// *ee_checkout, which passes the private package token: even a step that would
// be skipped in a merge group makes its whole job ineligible. The Docker E2E
// jobs relocate Docker's data-root before their builds, and that relocation is
// unverified on the Blacksmith 4-vCPU disk layout until a trusted disk canary.
const KEPT_HOSTED = {
  'backend-ci/migrated-database': 'private package token',
  'backend-ci/extended-overlay': 'private package token',
  'e2e-ci/e2e': 'Docker data-root relocation unverified on the 4-vCPU disk layout',
  'e2e-ci/skills': 'Docker data-root relocation unverified on the 4-vCPU disk layout',
  'e2e-ci/campaign-executor': 'Docker data-root relocation unverified on the 4-vCPU disk layout',
  'e2e-ci/error-feed': 'Docker data-root relocation unverified on the 4-vCPU disk layout',
};
// Jobs whose condition used GitHub's implicit success(). Once queue-pool sits
// among their ancestors (skipped on every run without the opt-in) that would
// skip them, so they name !cancelled() and each other need's success instead.
const EXPLICIT_SUCCESS = {
  'backend-ci': ['policy-self-test', 'changes', 'update-safety', 'plan', 'saml-multiworker', 'migrated-database',
    'agentic-eval', 'extended-overlay', 'slim-smoke', 'code-executor-base-pin'],
  'e2e-ci': ['changes', 'skill-packages', 'application-wheels', 'lock-wheels', 'campaign-executor', 'skills-journeys',
    'error-feed'],
  'python-types': ['changes', 'mypy-baseline'],
};

test('every queue workflow asks one hosted job, run from the target branch, whether the candidate may use the paid pool', () => {
  const reference = parse(read(workflowFile('backend-ci'))).jobs['queue-pool'];
  for (const name of POOL_WORKFLOWS) {
    const job = parse(read(workflowFile(name))).jobs['queue-pool'];
    assert.ok(job, `${name}: queue-pool`);
    // Only under the opt-in, so a skipped pool job (no output) means hosted.
    assert.equal(job.if, OPT_IN, name);
    for (const ctx of contexts()) assert.equal(evaluate(job.if, ctx), optedIn(ctx), `${name}: ${JSON.stringify(ctx)}`);
    assert.equal(job['runs-on'], 'ubuntu-latest', name);
    assert.equal(job['timeout-minutes'], 5, name);
    // A lost runner or the job timeout leaves no answer (hosted) and does not
    // fail the workflow, so it cannot turn a required aggregate red.
    assert.equal(job['continue-on-error'], true, name);
    assert.equal(job.needs, undefined, name);
    assert.deepEqual(job.permissions, { contents: 'read', 'pull-requests': 'read' }, name);
    assert.deepEqual(job.outputs, { pool: '${{ steps.pool.outputs.pool }}' }, name);
    assert.equal(job.steps.length, 2, name);
    const [checkout, check] = job.steps;
    // The landed target branch, never the candidate: under HEADGREEN base_sha
    // can be an unlanded entry ahead, and head_sha is the candidate itself.
    assert.equal(checkout.uses, CHECKOUT, name);
    // A failed or slow step answers hosted instead of failing the job, which
    // would fail the called backend-ci and so the queue wrapper's required check.
    for (const step of [checkout, check]) {
      assert.equal(step['continue-on-error'], true, name);
      assert.equal(step['timeout-minutes'], 2, name);
    }
    assert.deepEqual(checkout.with, {
      ref: '${{ github.event.merge_group.base_ref }}',
      'persist-credentials': false,
      'sparse-checkout': '.github/scripts',
    }, name);
    assert.doesNotMatch(JSON.stringify(job), /base_sha|head_sha|github\.sha|secrets/, name);
    assert.equal(check.id, 'pool', name);
    assert.deepEqual(check.env, { GH_TOKEN: '${{ github.token }}' }, name);
    assert.ok(check.run.includes(`python3 -I ${FORK_CHECK}\n`), name);
    assert.deepEqual(job, reference, `${name}: the same job as backend-ci's`);
  }
  // The script gives up (and answers hosted itself) before the step timeout,
  // with room for one last request.
  const script = read(FORK_CHECK);
  const constant = name => Number(new RegExp(`^${name} = (\\d+)$`, 'm').exec(script)[1]);
  assert.ok(constant('DEADLINE') + constant('REQUEST_SECONDS') < reference.steps[1]['timeout-minutes'] * 60);
  assert.ok(reference.steps.reduce((sum, step) => sum + step['timeout-minutes'], 0) < reference['timeout-minutes']);
  // The queue wrapper starts no fork check of its own: it reads backend-ci's.
  const wrapper = parse(read(workflowFile('backend-queue-ci')));
  assert.equal(wrapper.jobs['queue-pool'], undefined);
  assert.deepEqual(parse(read(workflowFile('backend-ci'))).on.workflow_call.outputs.pool.value,
    '${{ jobs.queue-pool.outputs.pool }}');
  // A target branch without the script yet answers hosted.
  const run = reference.steps[1].run;
  const dir = mkdtempSync(path.join(tmpdir(), 'queue-pool-'));
  try {
    const output = path.join(dir, 'output');
    writeFileSync(output, '');
    const result = spawnSync('bash', ['--noprofile', '--norc', '-eo', 'pipefail', '-c', run],
      { cwd: dir, encoding: 'utf8', env: { PATH: process.env.PATH, GITHUB_OUTPUT: output } });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, 'utf8'), 'pool=hosted\n');
  } finally { rmSync(dir, { recursive: true, force: true }); }
  // Each calling job grants exactly what the called workflows ask for (a job
  // asking for more than its caller grants fails the whole run at startup);
  // the pull request read stays on those jobs, not on the caller's workflow.
  const requested = file => {
    const workflow = parse(read(file));
    const scopes = {};
    const add = permissions => {
      for (const [scope, level] of Object.entries(permissions ?? {})) if (scopes[scope] !== 'write') scopes[scope] = level;
    };
    add(workflow.permissions);
    for (const job of Object.values(workflow.jobs)) {
      assert.equal(typeof (job.permissions ?? {}), 'object', file);
      add(job.permissions);
      if (job.uses) add(requested(job.uses.replace(/^\.\//, '')));
    }
    return scopes;
  };
  for (const [caller, id] of [['backend-queue-ci', 'backend'], ['retarget-proof', 'retarget-backend'], ['retarget-proof', 'retarget-e2e']]) {
    const workflow = parse(read(workflowFile(caller)));
    const job = workflow.jobs[id];
    assert.equal(workflow.permissions['pull-requests'], undefined, caller);
    const asked = requested(job.uses.replace(/^\.\//, ''));
    assert.equal(asked['pull-requests'], 'read', `${caller}/${id}`);
    assert.deepEqual(job.permissions, asked, `${caller}/${id}`);
  }
});

test('the Skills journeys worker follows queue-pool fail-closed: paid label only on a blacksmith answer, else a failing hosted hold', () => {
  const { jobs } = parse(read(workflowFile('skills-e2e-journeys')));
  assert.deepEqual(Object.keys(jobs).sort(), ['queue-hold', 'queue-pool', 'worker']);
  const { 'queue-pool': pool, 'queue-hold': hold, worker } = jobs;
  // The same check as E2E CI's queue-pool, but not behind the opt-in: the
  // worker's paid label does not follow BACKEND_QUEUE_RUNNER, so every
  // upstream merge group asks.
  const reference = parse(read(workflowFile('e2e-ci'))).jobs['queue-pool'];
  assert.equal(pool.if, JOURNEYS_POOL_IF);
  assert.doesNotMatch(JSON.stringify(pool), /BACKEND_QUEUE_RUNNER/);
  assert.equal(pool.needs, undefined);
  for (const key of ['runs-on', 'timeout-minutes', 'permissions', 'outputs', 'steps'])
    assert.deepEqual(pool[key], reference[key], `skills-e2e-journeys/queue-pool: ${key}`);
  // The worker never changes label; whether it starts is the pool answer.
  assert.equal(worker['runs-on'], JOURNEYS_PAID);
  assert.equal(worker.env.RUNNER_LABEL, JOURNEYS_PAID);
  assert.deepEqual(worker.permissions, { contents: 'read' });
  assert.deepEqual(needsOf(worker), ['queue-pool']);
  // The hold is hosted, holds nothing, and fails (never a passing skip).
  assert.deepEqual(needsOf(hold), ['queue-pool']);
  assert.equal(hold['runs-on'], 'ubuntu-latest');
  assert.deepEqual(hold.permissions, {});
  assert.equal(hold.strategy, undefined);
  assert.equal(hold['continue-on-error'] ?? false, false);
  assert.equal(hold.steps.length, 1);
  assert.equal(hold.steps[0].uses, undefined);
  assert.equal(hold.steps[0]['continue-on-error'] ?? false, false);
  assert.match(hold.steps[0].run, /::error\b/);
  assert.match(hold.steps[0].run, /\n *exit 1\s*$/);
  let paidSeen = false;
  let heldSeen = false;
  for (const event_name of ['merge_group', 'pull_request', 'push', 'workflow_dispatch', 'schedule'])
    for (const repository of [UPSTREAM, 'someone/future-agi'])
      for (const head of [repository, 'someone/fork'])
        for (const BACKEND_QUEUE_RUNNER of ['', 'hosted', 'blacksmith', 'blacksmith-overflow'])
          // A skipped queue-pool job has no output: GitHub gives '' for it.
          for (const result of ['success', 'failure', 'skipped', 'cancelled'])
            for (const answer of ['', 'hosted', 'blacksmith', 'BLACKSMITH', 'unknown'])
              for (const journeys of ['[]', '["j3","063"]'])
                for (const cancelled of [false, true]) {
                  const event = event_name === 'pull_request' ? { pull_request: { head: { repo: { full_name: head } } } } : {};
                  const ctx = {
                    github: { event_name, repository, event }, vars: { BACKEND_QUEUE_RUNNER }, inputs: { journeys },
                    needs: { 'queue-pool': { result, outputs: { pool: answer } } }, cancelled: () => cancelled,
                  };
                  const label = JSON.stringify({ ...ctx, cancelled });
                  const group = event_name === 'merge_group';
                  const paid = result === 'success' && answer.toLowerCase() === 'blacksmith';
                  const sameRepo = event_name !== 'pull_request' || head === repository;
                  const runs = evaluate(inner(worker.if), ctx);
                  const holds = evaluate(inner(hold.if), ctx);
                  assert.equal(runs, !cancelled && sameRepo && (!group || paid), label);
                  assert.equal(holds, !cancelled && group && journeys !== '[]' && !paid, label);
                  // Fail-closed: a merge group reaches the paid label only on a
                  // successful blacksmith answer, whatever the switch says.
                  if (group && runs) assert.ok(paid, label);
                  // A selected merge group gets exactly one of the two.
                  if (group && journeys !== '[]' && !cancelled) assert.notEqual(runs, holds, label);
                  paidSeen ||= group && runs;
                  heldSeen ||= holds;
                }
  assert.ok(paidSeen && heldSeen);
});

test('the fork check passes its own tests, and both test runners start them', () => {
  execFileSync('python3', ['-I', '-B', fileURLToPath(new URL(FORK_CHECK_TEST, root))], { stdio: 'inherit' });
  const policy = parse(read(workflowFile('backend-ci'))).jobs['policy-self-test'];
  assert.ok(policy.steps.some(step => step.run === `python3 -I ${FORK_CHECK_TEST}`));
  const harness = parse(read(workflowFile('e2e-harness-selftest')));
  for (const trigger of ['pull_request', 'push'])
    for (const file of [FORK_CHECK, FORK_CHECK_TEST, workflowFile('retarget-proof')])
      assert.ok(harness.on[trigger].paths.includes(file), `${trigger}: ${file}`);
});

// The only conditions that still run a job below a skipped or failed ancestor:
// !cancelled() as the whole condition or its leftmost && term, or always().
// success() alone would still skip it and failure() would run it only on a
// failure, so neither is accepted, including as a later && term
// (`!cancelled() && success()` re-applies success() over every ancestor).
const SURVIVES_SKIPPED = /^(?:\$\{\{ (?:!cancelled\(\)(?: && (?![\s\S]*\b(?:success|failure)\(\))[\s\S]+)?|always\(\)) \}\}|always\(\))$/;

test('a skipped or failed queue-pool never skips a job', () => {
  for (const name of POOL_WORKFLOWS) {
    const text = read(workflowFile(name));
    // No verdict reads the pool job's result: it picks runners only.
    // Dotted, bracketed (either quote) and jq-path forms of the pool job's result.
    assert.doesNotMatch(text, /needs\.queue-pool\.result|\[\s*['"]queue-pool['"]\s*\]|\.\s*"queue-pool"/, name);
    const { jobs } = parse(text);
    // Every job with queue-pool among its ancestors.
    const below = new Set(['queue-pool']);
    for (let grew = true; grew;) {
      grew = false;
      for (const [id, job] of Object.entries(jobs))
        if (!below.has(id) && needsOf(job).some(need => below.has(need))) { below.add(id); grew = true; }
    }
    below.delete('queue-pool');
    for (const id of below) {
      const condition = String(jobs[id].if ?? '');
      // !cancelled() or always() turns off the implicit success() over every
      // ancestor; a condition that never names queue-pool cannot depend on its result.
      assert.match(condition, SURVIVES_SKIPPED, `${name}/${id}: ${condition}`);
      assert.doesNotMatch(condition, /queue-pool/, `${name}/${id}`);
      // A called workflow's first jobs inherit the calling job's ancestors.
      if (jobs[id].uses) {
        const called = parse(read(jobs[id].uses.replace(/^\.\//, ''))).jobs;
        for (const [calledId, job] of Object.entries(called))
          if (needsOf(job).length === 0)
            assert.match(String(job.if ?? ''), SURVIVES_SKIPPED, `${jobs[id].uses}/${calledId}`);
      }
    }
    for (const id of EXPLICIT_SUCCESS[name] ?? []) {
      const condition = jobs[id].if;
      assert.ok(condition.startsWith('${{ !cancelled()'), `${name}/${id}: ${condition}`);
      for (const need of needsOf(jobs[id]).filter(need => need !== 'queue-pool'))
        assert.ok(condition.includes(`needs.${need}.result == 'success'`), `${name}/${id}: ${need}`);
    }
  }
  // Two independent jobs keep their exact old outcome (implicit success over changes, plus the plan flag).
  const backend = parse(read(workflowFile('backend-ci'))).jobs;
  for (const id of ['plan', 'slim-smoke']) {
    for (const changes of ['success', 'failure', 'cancelled', 'skipped'])
      for (const pool of ['success', 'failure', 'skipped'])
        for (const flag of ['true', 'false', ''])
          for (const cancelled of [false, true]) {
            const ctx = { cancelled: () => cancelled, needs: {
              changes: { result: changes, outputs: { backend: flag } }, 'queue-pool': { result: pool, outputs: { pool: '' } } } };
            assert.equal(evaluate(inner(backend[id].if), ctx), !cancelled && changes === 'success' && flag === 'true', `${id}: ${JSON.stringify(ctx)}`);
          }
  }
});

test('all eligible backend, E2E and Python types queue jobs use the selected pool', () => {
  const harness = parse(read(workflowFile('e2e-harness-selftest')));
  const callerTargets = {
    'backend-queue-ci/backend': 'backend-ci',
    'e2e-ci/skills-journeys': 'skills-e2e-journeys',
  };
  const hostedOnlyWhen = {
    'backend-ci/shard-runner': "github.event_name == 'merge_group' && github.repository == 'future-agi/future-agi' && vars.BACKEND_QUEUE_RUNNER == 'blacksmith-overflow'",
    'backend-ci/timings': "${{ !cancelled() && github.event_name == 'push' && github.ref == 'refs/heads/dev' }}",
    'backend-ci/candidate-receipt': "${{ !cancelled() && github.event_name == 'pull_request' && needs.backend-tests.result == 'success' && needs.changes.outputs.backend == 'true' }}",
    'e2e-ci/candidate-receipt': "${{ !cancelled() && github.event_name == 'pull_request' && needs.e2e-tests.result == 'success' && needs.changes.outputs.any == 'true' }}",
  };
  const pinnedUbuntu = new Set(['backend-ci/plan', 'backend-ci/test', 'backend-ci/saml-multiworker', 'backend-ci/agentic-eval']);
  // Only the report job's harness install changes its Yarn cache off pool.
  const yarnJobs = new Set(['e2e-ci/report']);
  const moved = {};
  for (const name of WORKFLOWS) {
    const file = workflowFile(name);
    for (const trigger of ['pull_request', 'push']) assert.ok(harness.on[trigger].paths.includes(file), file);
    const workflow = parse(read(file)); // Resolve YAML aliases before inspecting env, inputs and steps.
    for (const [id, job] of Object.entries(workflow.jobs)) {
      const key = `${name}/${id}`;
      const permissions = job.permissions ?? workflow.permissions;
      assert.notEqual(permissions, 'write-all', key);
      assert.notEqual(permissions?.['id-token'], 'write', key);
      assert.equal(job.secrets, undefined, `${key}: no forwarded secrets`);
      const isShard = key === 'backend-ci/test';
      let config = JSON.stringify([workflow.env, job]).replace(/\bsecrets\.GITHUB_TOKEN(?![\w-])/gi, '');
      if (isShard) {
        // Only the existing guard and internal-only checkout (pinned by the shard tests).
        config = config.replace("${{ secrets.EE_REPO_READ_TOKEN != '' }}", '').replace('${{ secrets.EE_REPO_READ_TOKEN }}', '');
      }
      const hasPrivateInput = /\bsecrets\s*(?:\.\s*[\w-]+|\[)/i.test(config)
        || [...config.matchAll(/\$\{\{([\s\S]*?)\}\}/g)].some(([, expr]) => /\bsecrets\b/i.test(expr));
      assert.equal(hasPrivateInput, KEPT_HOSTED[key] === 'private package token', `${key}: private credential reference`);
      if (job.uses) {
        assert.ok(Object.hasOwn(callerTargets, key), `${key}: qualify this reusable workflow's runners`);
        assert.equal(job.uses, `./.github/workflows/${callerTargets[key]}.yml`, key);
        continue; // This call schedules no runner; the callee is inspected in the same loop.
      }
      if (id === 'queue-pool') continue; // Hosted, checked above (the journeys' one in its own test).
      const actual = job['runs-on'];
      if (Object.hasOwn(KEPT_HOSTED, key)) {
        assert.equal(actual, KEPT_HOSTED[key] === 'private package token' ? HOSTED : 'ubuntu-latest', `${key}: ${KEPT_HOSTED[key]}`);
        assert.ok(!needsOf(job).includes('queue-pool'), `${key}: reads no pool choice`);
        for (const step of job.steps.filter(step => step.uses?.startsWith('actions/setup-node@')))
          assert.equal(step.with.cache, 'yarn', `${key}: the hosted Yarn cache as before`);
        continue;
      }
      if (Object.hasOwn(hostedOnlyWhen, key)) {
        assert.equal(job.if, hostedOnlyWhen[key], `${key}: no job under the plain opt-in`);
        assert.equal(actual, 'ubuntu-latest', key);
        continue;
      }
      // Not moved by the switch: the worker keeps its paid label and starts in a
      // merge group only on its own queue-pool's blacksmith answer; otherwise the
      // hosted hold fails. Both are pinned by the journeys test below.
      if (key === 'skills-e2e-journeys/worker') {
        assert.equal(actual, JOURNEYS_PAID, key);
        assert.deepEqual(needsOf(job), ['queue-pool'], key);
        continue;
      }
      if (key === 'skills-e2e-journeys/queue-hold') {
        assert.equal(actual, 'ubuntu-latest', key);
        assert.deepEqual(needsOf(job), ['queue-pool'], key);
        continue;
      }
      (moved[name] ??= []).push(id);
      if (key === 'backend-queue-ci/backend-tests') {
        // The called backend-ci's queue-pool answer, passed up as its pool output.
        assert.deepEqual(needsOf(job), ['backend'], key);
        assert.equal(actual, `\${{ ${WRAPPER_POOL} && '${OFF_POOL}' || 'ubuntu-latest' }}`, key);
        for (const ctx of contexts()) {
          const passed = { ...ctx, needs: { backend: { outputs: { pool: ctx.needs['queue-pool'].outputs.pool } } } };
          assert.equal(evaluate(inner(actual), passed), poolSaysPaid(ctx) ? OFF_POOL : 'ubuntu-latest', `${key}: ${JSON.stringify(ctx)}`);
        }
        continue;
      }
      assert.ok(needsOf(job).includes('queue-pool'), `${key}: reads the pool choice`);
      const hosted = pinnedUbuntu.has(key) ? HOSTED : 'ubuntu-latest';
      const gate = isShard ? SELECTION : POOL;
      assert.equal(actual, `\${{ ${gate} && '${OFF_POOL}' || '${hosted}' }}`, key);
      let offPoolSeen = false;
      for (const ctx of contexts()) {
        const offPool = isShard ? wantsOffPool(ctx) : poolSaysPaid(ctx);
        // The plain opt-in reaches the paid pool only through queue-pool's answer.
        if (offPool && !isShard) assert.ok(optedIn(ctx), `${key}: ${JSON.stringify(ctx)}`);
        assert.equal(evaluate(inner(actual), ctx), offPool ? OFF_POOL : hosted, `${key}: ${JSON.stringify(ctx)}`);
        // A skipped pool job (no output) or a hosted answer keeps the old label.
        if (optedIn(ctx) && !poolSaysPaid(ctx)) assert.equal(evaluate(inner(actual), ctx), hosted, key);
        offPoolSeen ||= offPool;
      }
      assert.ok(offPoolSeen, key);
      // A step setting gives its paid value exactly when this job's runs-on picks
      // the paid label, so a candidate answered hosted keeps the old settings.
      const followsRunsOn = (setting, paid, old) => {
        assert.ok(!isShard, key);
        for (const ctx of contexts())
          assert.equal(evaluate(inner(setting), ctx), evaluate(inner(actual), ctx) === OFF_POOL ? paid : old, `${key}: ${JSON.stringify(ctx)}`);
      };
      for (const step of job.steps) {
        if (step.uses?.startsWith('actions/setup-node@')) {
          const expected = yarnJobs.has(key) ? `\${{ ${STEP_HOSTED} && 'yarn' || '' }}` : undefined;
          assert.equal(step.with?.cache, expected, key);
          if (expected) followsRunsOn(expected, '', 'yarn');
        }
        // Queue-ref cache writes may retain the Temporal archive and lock wheels:
        // the producers verify their bytes against pinned hashes before distributing them.
        if (step.uses?.startsWith('actions/cache@')) {
          const paths = { 'backend-ci/plan': ['temporal-archive', 'lock-wheels-cache'], 'e2e-ci/lock-wheels': ['lock-wheels-cache'] };
          assert.ok(paths[key]?.some(path => step.with.path === `\${{ runner.temp }}/${path}`), `${key}: unexpected writable cache`);
        }
        assert.ok(!step.uses?.startsWith('actions/cache/save@'), `${key}: no cache save off pool`);
        if (step.uses === './.github/actions/backend-test-packages') {
          assert.equal(step.with?.['cache-key-prefix'], `\${{ ${STEP_PAID} && 'mq-bs-' || '' }}`, key);
          followsRunsOn(step.with['cache-key-prefix'], 'mq-bs-', '');
        }
        if (step.uses?.startsWith('astral-sh/setup-uv@')) {
          // These E2E steps already skip this cache on either pool.
          const neverCached = ['e2e-ci/skill-packages', 'e2e-ci/application-wheels'].includes(key);
          assert.equal(step.with?.['enable-cache'], neverCached ? false : `\${{ ${STEP_HOSTED} }}`, key);
          if (!neverCached) followsRunsOn(step.with['enable-cache'], false, true);
        }
        if (!isShard && step.uses?.startsWith('actions/checkout@') && step.if !== "github.event_name == 'pull_request'") {
          const persist = step.with?.['persist-credentials'];
          assert.ok(persist === false || persist === `\${{ ${STEP_HOSTED} }}`, `${key}: off-pool checkout must not persist credentials`);
          if (persist !== false) followsRunsOn(persist, false, true);
        }
      }
    }
  }
  assert.deepEqual(moved, MOVED);
});
