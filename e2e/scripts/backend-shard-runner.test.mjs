import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { parse } from 'yaml';
import { contexts, evaluate, HOSTED, inner, OFF_POOL, SELECTION, UPSTREAM, wantsOffPool } from './queue-runner-test-helpers.mjs';

// The backend merge-queue shards can run off the hosted pool (Blacksmith),
// off by default. These pins keep hosted the default, the off-pool label
// reachable only under the merge-group/repository/variable guard, and the
// off-pool leg read-only towards everything the hosted runs share.
const repo = fileURLToPath(new URL('../../', import.meta.url));
const read = file => readFileSync(path.join(repo, file), 'utf8');
const ciFile = '.github/workflows/backend-ci.yml';
const ciText = read(ciFile);
const ci = parse(ciText);
const shard = ci.jobs.test;
const route = ci.jobs['shard-runner'];
// Raw job text, for comments next to action pins.
const rawJob = (text, name, next) => text.split(`\n  ${name}:\n`)[1].split(`\n  ${next}:`)[0];

test('only the test matrix makes pytest, metrics and agentic eval shards', () => {
  // The test job reads test_matrix: the shard inventory plus the unsharded
  // attachment legs. The shards output stays the bare inventory that the
  // collection and timing jobs compare against.
  const shardJobs = Object.entries(ci.jobs)
    .filter(([, job]) => /needs\.changes\.outputs\.(?:shards|test_matrix)\b/.test(String(job.strategy?.matrix ?? '')))
    .map(([id]) => id);
  assert.deepEqual(shardJobs, ['test']);
  assert.equal(ci.jobs.changes.outputs.shards, '${{ steps.shards.outputs.matrix }}');
  assert.equal(ci.jobs.changes.outputs.test_matrix, '${{ steps.shards.outputs.test_matrix }}');
  const legs = ci.jobs.changes.steps.find(step => step.id === 'shards').run;
  for (const name of ['legs main pytest ', 'legs metrics metrics ', 'legs agentic_eval "agentic eval" ']) assert.ok(legs.includes(name), name);
  assert.equal(shard.name, '${{ matrix.name }} shard ${{ matrix.group }}');
  assert.equal(shard.strategy.matrix, '${{ fromJSON(needs.changes.outputs.test_matrix) }}');
});

test('hosted by default; the off-pool label only for an opted-in merge group in this repository', () => {
  const runsOn = shard['runs-on'];
  assert.equal(runsOn, `\${{ ${SELECTION} && '${OFF_POOL}' || '${HOSTED}' }}`);
  // Only repository variables, the event, the repository and the two pool
  // jobs' outputs choose the label: nothing a pull request's head or body sets.
  const refs = new Set(inner(runsOn).match(/\b(?:github|vars|needs|inputs|secrets|env|matrix|steps|runner|job)\.[\w.-]+/g));
  assert.deepEqual([...refs].sort(), ['github.event_name', 'github.repository', 'needs.queue-pool.outputs.pool',
    'needs.shard-runner.outputs.runner', 'vars.BACKEND_QUEUE_RUNNER']);
  let offPool = 0;
  for (const ctx of contexts()) {
    const label = evaluate(inner(runsOn), ctx);
    assert.equal(label, wantsOffPool(ctx) ? OFF_POOL : HOSTED, JSON.stringify(ctx));
    if (label === OFF_POOL) offPool += 1;
  }
  assert.ok(offPool > 0);
  // The switch value is case-insensitive, as GitHub compares it.
  const mixedCase = { github: { event_name: 'merge_group', repository: UPSTREAM }, vars: { BACKEND_QUEUE_RUNNER: 'Blacksmith' },
    needs: { 'shard-runner': { outputs: { runner: '' } }, 'queue-pool': { outputs: { pool: 'blacksmith' } } } };
  assert.equal(evaluate(inner(runsOn), mixedCase), OFF_POOL);
  // Plain blacksmith without queue-pool's answer (skipped, failed, or a fork in the candidate) stays hosted.
  for (const pool of ['', 'hosted'])
    assert.equal(evaluate(inner(runsOn), { ...mixedCase, needs: { ...mixedCase.needs, 'queue-pool': { outputs: { pool } } } }), HOSTED);
  // Overflow needs a saturated queue AND queue-pool's no-fork answer. queue-pool
  // is skipped under overflow (no output), so a saturated queue alone stays hosted.
  const overflow = (runner, pool) => ({ github: { event_name: 'merge_group', repository: UPSTREAM },
    vars: { BACKEND_QUEUE_RUNNER: 'blacksmith-overflow' },
    needs: { 'shard-runner': { outputs: { runner } }, 'queue-pool': { outputs: { pool } } } });
  for (const runner of ['', 'hosted', 'blacksmith'])
    for (const pool of ['', 'hosted', 'blacksmith']) {
      const ctx = overflow(runner, pool);
      const expected = runner === 'blacksmith' && pool === 'blacksmith' ? OFF_POOL : HOSTED;
      assert.equal(evaluate(inner(runsOn), ctx), expected, JSON.stringify(ctx));
      assert.equal(wantsOffPool(ctx), expected === OFF_POOL, JSON.stringify(ctx));
    }
  // Every copy of the selection (runs-on, the guard's if and RUNNER_LABEL) carries the pool term on both branches.
  assert.equal(ciText.split(SELECTION).length - 1, 3);
  assert.equal(inner(runsOn).match(/needs\.queue-pool\.outputs\.pool == 'blacksmith'/g).length, 2);
  // Kill switch: with the variable unset, every event in every repository is hosted.
  for (const ctx of contexts()) {
    ctx.vars.BACKEND_QUEUE_RUNNER = '';
    assert.equal(evaluate(inner(runsOn), ctx), HOSTED);
  }
});

// The GCE watchdog's term in the shard condition: the hosted shards run unless
// it ran and chose the GCE pool (or failed). Skipped on every run outside a
// routed merge group, so the shards are as before.
const GCE_HOSTED = "(needs.gce.result == 'skipped' || needs.gce.result == 'success' && needs.gce.outputs.leg == 'hosted')";

test('the shard condition is implicit success() over changes and plan whatever the pool jobs did', () => {
  assert.deepEqual(shard.needs, ['changes', 'plan', 'shard-runner', 'queue-pool', 'gce']);
  // saml-multiworker needs changes and plan too (and queue-pool for its own
  // label), so it names the same results: it runs only when the run is not
  // cancelled, both succeeded, and the plan selected the backend suite. The
  // shards add only the GCE watchdog's term.
  const sibling = ci.jobs['saml-multiworker'];
  assert.deepEqual(sibling.needs, ['changes', 'plan', 'queue-pool']);
  assert.equal(shard.if, sibling.if.replace(/ \}\}$/, ` && ${GCE_HOSTED} }}`));
  const condition = inner(shard.if);
  const watchdog = [['skipped', ''], ['success', 'hosted'], ['success', 'gce'], ['success', ''], ['failure', ''],
    ['cancelled', '']];
  for (const changes of ['success', 'failure', 'cancelled', 'skipped'])
    for (const plan of ['success', 'failure', 'cancelled', 'skipped'])
      for (const routed of ['success', 'failure', 'cancelled', 'skipped'])
        for (const pooled of ['success', 'failure', 'skipped'])
          for (const backend of ['true', 'false', ''])
            for (const cancelled of [false, true])
              for (const [watched, leg] of watchdog) {
                const ctx = { cancelled: () => cancelled, needs: {
                  changes: { result: changes, outputs: { backend } }, plan: { result: plan },
                  'shard-runner': { result: routed, outputs: { runner: '' } },
                  'queue-pool': { result: pooled, outputs: { pool: '' } },
                  gce: { result: watched, outputs: { leg } } } };
                const implicitSuccess = !cancelled && changes === 'success' && plan === 'success';
                const hostedLeg = watched === 'skipped' || (watched === 'success' && leg === 'hosted');
                assert.equal(evaluate(condition, ctx), implicitSuccess && backend === 'true' && hostedLeg, JSON.stringify(ctx));
              }
  assert.doesNotMatch(shard.if, /shard-runner|queue-pool/);
  // The required aggregate does not wait for the route job.
  assert.equal(ci.jobs['backend-tests'].needs.includes('shard-runner'), false);
});

test('the first shard step fails an off-pool job outside an OSS merge group and records provenance', () => {
  const [guard, checkout] = shard.steps;
  assert.equal(guard.id, 'off-pool-guard');
  assert.equal(guard.if, `\${{ ${SELECTION} || runner.environment == 'self-hosted' }}`);
  assert.equal(guard.env.RUNNER_LABEL, shard['runs-on']);
  assert.equal(guard['working-directory'], '.'); // before checkout: futureagi/ does not exist yet
  assert.equal(guard['continue-on-error'], undefined);
  assert.match(checkout.uses, /^actions\/checkout@[0-9a-f]{40}$/);
  // Off the hosted pool the job token is not left in .git/config; hosted
  // (guard skipped) keeps the default, true.
  assert.deepEqual(checkout.with, { 'persist-credentials': "${{ steps.off-pool-guard.outcome != 'success' }}" });
  for (const [outcome, persist] of [['success', false], ['skipped', true]])
    assert.equal(evaluate(inner(checkout.with['persist-credentials']), { steps: { 'off-pool-guard': { outcome } } }), persist);
  // The guard's one secret reference is whether the EE token is set, never its value.
  assert.equal(guard.env.HAS_EE_TOKEN, "${{ secrets.EE_REPO_READ_TOKEN != '' }}");
  const guardEnv = { ...guard.env };
  delete guardEnv.HAS_EE_TOKEN;
  assert.doesNotMatch(JSON.stringify({ ...guard, env: guardEnv }), /secrets/);
  // Skipped on every hosted shard job.
  for (const ctx of contexts()) {
    const hosted = !wantsOffPool(ctx);
    for (const environment of ['github-hosted', ''])
      assert.equal(evaluate(inner(guard.if), { ...ctx, runner: { environment } }), !hosted);
    assert.equal(evaluate(inner(guard.if), { ...ctx, runner: { environment: 'self-hosted' } }), true);
  }
  const dir = mkdtempSync(path.join(tmpdir(), 'shard-guard-'));
  try {
    const summary = path.join(dir, 'summary');
    const run = env => {
      writeFileSync(summary, '');
      return spawnSync('bash', ['--noprofile', '--norc', '-eo', 'pipefail', '-c', guard.run], { encoding: 'utf8', env: {
        PATH: process.env.PATH, GITHUB_STEP_SUMMARY: summary, GITHUB_EVENT_NAME: 'merge_group', GITHUB_REPOSITORY: UPSTREAM,
        GITHUB_RUN_ID: '123456', GITHUB_RUN_ATTEMPT: '2', GITHUB_SHA: 'a'.repeat(40), RUNNER_NAME: 'bs-runner-1',
        RUNNER_LABEL: OFF_POOL, RUNNER_SWITCH: 'blacksmith', SHARD: 'pytest shard 3', IS_INTERNAL_RUN: 'false',
        HAS_EE_TOKEN: 'false', ...env,
      } });
    };
    let result = run({});
    assert.equal(result.status, 0, result.stderr + result.stdout);
    const record = readFileSync(summary, 'utf8');
    for (const text of [OFF_POOL, '123456 attempt 2', 'bs-runner-1', 'pytest shard 3', 'switch: blacksmith'])
      assert.ok(record.includes(text), text);
    for (const env of [
      { GITHUB_EVENT_NAME: 'pull_request' }, { GITHUB_EVENT_NAME: 'push' }, { GITHUB_EVENT_NAME: 'workflow_dispatch' },
      { GITHUB_REPOSITORY: 'someone/future-agi' },
      { IS_INTERNAL_RUN: 'true' }, { IS_INTERNAL_RUN: '' }, { IS_INTERNAL_RUN: 'unknown' },
      { HAS_EE_TOKEN: 'true' }, { HAS_EE_TOKEN: '' }, { HAS_EE_TOKEN: 'unknown' },
    ]) {
      result = run(env);
      assert.equal(result.status, 1, JSON.stringify(env));
      assert.match(result.stdout, /::error title=Off-pool shard::/);
      // Provenance is written before the verdict, so a refused job has it too.
      assert.ok(readFileSync(summary, 'utf8').includes(OFF_POOL));
    }
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('shard and route jobs hold read-only tokens and no path forwards a secret', () => {
  assert.deepEqual(ci.permissions, { contents: 'read' });
  assert.deepEqual(shard.permissions, { contents: 'read' });
  assert.deepEqual(route.permissions, { actions: 'read', contents: 'read' });
  // One optional secret, the EE read token. Only the release gate forwards it
  // (an approved tag push, an internal run); every other caller forwards none.
  assert.deepEqual(ci.on.workflow_call.secrets, { EE_REPO_READ_TOKEN: { required: false } });
  const queueText = read('.github/workflows/backend-queue-ci.yml');
  assert.doesNotMatch(queueText, /secrets\s*[:.[]/);
  assert.equal(parse(queueText).jobs.backend.secrets, undefined);
  const callers = [];
  for (const file of readdirSync(path.join(repo, '.github/workflows')).filter(name => /\.ya?ml$/.test(name))) {
    const text = read(`.github/workflows/${file}`);
    if (!text.includes('uses: ./.github/workflows/backend-ci.yml')) continue;
    assert.doesNotMatch(text, /secrets:\s*inherit/, file);
    for (const [id, job] of Object.entries(parse(text).jobs ?? {})) {
      if (job.uses !== './.github/workflows/backend-ci.yml') continue;
      callers.push(`${file}:${id}`);
      if (`${file}:${id}` !== 'release-images.yml:backend_tests') assert.equal(job.secrets, undefined, `${file}:${id}`);
      else assert.deepEqual(job.secrets, { EE_REPO_READ_TOKEN: '${{ secrets.EE_REPO_READ_TOKEN }}' });
    }
  }
  assert.deepEqual(callers.sort(), ['backend-queue-ci.yml:backend', 'release-images.yml:backend_tests', 'retarget-proof.yml:retarget-backend']);
  // The forwarding caller runs only on a release tag push or a dispatch, never for a pull request.
  assert.deepEqual(Object.keys(parse(read('.github/workflows/release-images.yml')).on).sort(), ['push', 'workflow_dispatch']);
  // The private package checkout stays internal-only, so it never runs where the guard allows.
  const ee = shard.steps.find(step => step.name === 'Checkout EE package (internal runs only)');
  assert.equal(ee.if, "env.IS_INTERNAL_RUN == 'true'");
  // Only the guard (whether the token is set) and that checkout name a secret.
  assert.deepEqual(shard.steps.filter(step => JSON.stringify(step).includes('secrets.')), [shard.steps[0], ee]);
});

test('the route job answers hosted unless the queue is saturated, and on any error', () => {
  // !cancelled() first: a skipped ancestor of the calling job (backend-queue-ci's route) must not skip it.
  assert.equal(route.if, "${{ !cancelled() && github.event_name == 'merge_group' && github.repository == 'future-agi/future-agi' && vars.BACKEND_QUEUE_RUNNER == 'blacksmith-overflow' }}");
  for (const ctx of contexts()) {
    assert.equal(evaluate(inner(route.if), ctx), ctx.github.event_name === 'merge_group' && ctx.github.repository === UPSTREAM
      && ctx.vars.BACKEND_QUEUE_RUNNER.toLowerCase() === 'blacksmith-overflow');
    assert.equal(evaluate(inner(route.if), { ...ctx, cancelled: () => true }), false);
  }
  assert.equal(route['runs-on'], 'ubuntu-latest');
  assert.equal(route['timeout-minutes'], 5);
  assert.equal(route.needs, undefined);
  assert.deepEqual(route.outputs, { runner: '${{ steps.route.outputs.runner }}' });
  // No checkout and no repository code: one inline step.
  assert.equal(route.steps.length, 1);
  const [step] = route.steps;
  assert.equal(step.uses, undefined);
  assert.equal(step.id, 'route');
  assert.equal(step['continue-on-error'], true);
  assert.equal(step.shell, 'bash');
  assert.deepEqual(step.env, { GH_TOKEN: '${{ github.token }}', THRESHOLD: '${{ vars.OVERFLOW_QUEUED_THRESHOLD }}' });

  const dir = mkdtempSync(path.join(tmpdir(), 'shard-route-'));
  try {
    const bin = path.join(dir, 'bin');
    const calls = path.join(dir, 'calls');
    const output = path.join(dir, 'output');
    mkdirSync(bin);
    writeFileSync(path.join(bin, 'gh'), '#!/usr/bin/env bash\nprintf \'%s\\n\' "$*" >> "$FAKE_CALLS"\n'
      + 'if [[ -n ${FAKE_FAIL:-} ]]; then echo "HTTP 502: Bad Gateway" >&2; exit 1; fi\nprintf \'%s\\n\' "$FAKE_COUNT"\n');
    writeFileSync(path.join(bin, 'timeout'), '#!/usr/bin/env bash\nshift\nexec "$@"\n');
    chmodSync(path.join(bin, 'gh'), 0o755);
    chmodSync(path.join(bin, 'timeout'), 0o755);
    const run = env => {
      writeFileSync(calls, '');
      writeFileSync(output, '');
      const result = spawnSync('bash', ['--noprofile', '--norc', '-eo', 'pipefail', '-c', step.run], { encoding: 'utf8', env: {
        PATH: `${bin}:${process.env.PATH}`, FAKE_CALLS: calls, GITHUB_OUTPUT: output,
        GITHUB_EVENT_NAME: 'merge_group', GITHUB_REPOSITORY: UPSTREAM, GH_TOKEN: 'fixture', ...env,
      } });
      assert.equal(result.status, 0, result.stderr);
      return { output: readFileSync(output, 'utf8'), calls: readFileSync(calls, 'utf8'), stdout: result.stdout };
    };
    for (const [threshold, count, expected] of [
      [undefined, '40', 'blacksmith'], [undefined, '39', 'hosted'], ['', '40', 'blacksmith'], ['', '0', 'hosted'],
      ['5', '5', 'blacksmith'], ['5', '4', 'hosted'], ['08', '8', 'blacksmith'], ['08', '7', 'hosted'],
      ['abc', '40', 'blacksmith'], ['abc', '39', 'hosted'], ['1e3', '39', 'hosted'], ['-1', '39', 'hosted'],
      [' 5', '39', 'hosted'], ['1234567', '39', 'hosted'],
      [undefined, 'null', 'hosted'], [undefined, '', 'hosted'], [undefined, '12abc', 'hosted'], [undefined, '-50', 'hosted'],
    ]) {
      const env = { FAKE_COUNT: count };
      if (threshold !== undefined) env.THRESHOLD = threshold;
      const result = run(env);
      assert.equal(result.output, `runner=${expected}\n`, JSON.stringify(env));
      assert.equal(result.calls, `api repos/${UPSTREAM}/actions/runs?status=queued&per_page=1 --jq .total_count\n`);
    }
    let result = run({ FAKE_FAIL: '1', FAKE_COUNT: '500' });
    assert.equal(result.output, 'runner=hosted\n');
    assert.match(result.stdout, /::warning title=Shard runner::/);
    // Outside an upstream merge group it never asks and answers hosted.
    for (const env of [{ GITHUB_EVENT_NAME: 'pull_request' }, { GITHUB_EVENT_NAME: 'push' }, { GITHUB_REPOSITORY: 'someone/future-agi' }]) {
      result = run({ ...env, FAKE_COUNT: '500' });
      assert.deepEqual([result.output, result.calls], ['runner=hosted\n', ''], JSON.stringify(env));
    }
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

test('off the hosted pool no cache is written that a hosted, dev, main, release or deploy run reads', () => {
  const environment = shard.steps.find(step => step.uses === './.github/actions/backend-test-packages/environment');
  assert.equal(environment.with['uv-cache'], "${{ steps.off-pool-guard.outcome == 'success' && 'false' || 'true' }}");
  assert.equal(environment.with['apt-cache-prefix'], "${{ steps.off-pool-guard.outcome == 'success' && 'mq-bs-' || '' }}");
  for (const [outcome, uv, prefix] of [['success', 'false', 'mq-bs-'], ['skipped', 'true', '']]) {
    const steps = { 'off-pool-guard': { outcome } };
    assert.equal(evaluate(inner(environment.with['uv-cache']), { steps }), uv);
    assert.equal(evaluate(inner(environment.with['apt-cache-prefix']), { steps }), prefix);
  }
  const envAction = parse(read('.github/actions/backend-test-packages/environment/action.yml'));
  const uvStep = envAction.runs.steps.find(step => step.uses?.startsWith('astral-sh/setup-uv@'));
  assert.equal(uvStep.with['enable-cache'], '${{ inputs.uv-cache }}');
  assert.equal(envAction.inputs['uv-cache'].default, 'true'); // hosted: as before
  const packagesStep = envAction.runs.steps.find(step => step.uses === './.github/actions/backend-test-packages');
  assert.deepEqual(packagesStep.with, { 'cache-key-prefix': '${{ inputs.apt-cache-prefix }}' });
  assert.equal(envAction.inputs['apt-cache-prefix'].default, '');
  const apt = parse(read('.github/actions/backend-test-packages/action.yml'));
  const caches = apt.runs.steps.filter(step => step.uses?.startsWith('actions/cache'));
  assert.equal(caches.length, 2);
  const rwCache = caches.find(step => step.uses.startsWith('actions/cache@'));
  const roCache = caches.find(step => step.uses.startsWith('actions/cache/restore@'));
  assert.ok(rwCache, 'read-write cache step for non-merge_group runs');
  assert.ok(roCache, 'read-only cache restore step for merge_group runs');
  assert.equal(rwCache.if, "github.event_name != 'merge_group'");
  assert.equal(roCache.if, "github.event_name == 'merge_group'");
  for (const step of [rwCache, roCache]) {
    assert.ok(step.with.key.startsWith('${{ inputs.cache-key-prefix }}backend-ci-apt-'), step.with.key);
    assert.equal(step.with['restore-keys'], undefined); // exact key only
  }
  assert.equal(apt.inputs['cache-key-prefix'].default, '');
  // The shard job itself touches no cache action, sticky disk or layer cache.
  const shardText = rawJob(ciText, 'test', 'saml-multiworker');
  assert.doesNotMatch(shardText, /actions\/cache|useblacksmith\/|stickydisk|docker\/setup-buildx|build-push-action/);
  // The mq-bs- keys appear only here, so no other workflow restores them.
  for (const file of readdirSync(path.join(repo, '.github/workflows')).filter(name => /\.ya?ml$/.test(name)))
    if (file !== 'backend-ci.yml') assert.doesNotMatch(read(`.github/workflows/${file}`), /mq-bs-/, file);
  // Artifact retention is unchanged: only the collection record and the
  // contract-responses upload (the report-only drift job's input) set their
  // own. The latter is uploaded on dev pushes alone, so no PR, merge-queue,
  // Retarget or off-pool shard writes it.
  const uploads = shard.steps.filter(step => step.uses?.startsWith('actions/upload-artifact@'));
  assert.deepEqual(uploads.map(step => step.with['retention-days']), [undefined, 3, 1, undefined, 3]);
  const responses = uploads[2];
  assert.equal(responses.name, 'Upload the recorded API responses (report-only drift job)');
  assert.ok(responses.with.name.startsWith('contract-responses-'), responses.with.name);
  // Pinned whole, so no clause can be dropped, negated or or-ed: dev pushes only.
  assert.equal(responses.if,
    "${{ !cancelled() && github.workflow == 'Backend CI' && github.event_name == 'push' && "
    + "github.ref == 'refs/heads/dev' && steps.run-shard.conclusion != 'skipped' }}");
});

test('both legs run the same setup steps, pinned, with no extra Docker access', () => {
  // Only the guard's own condition names the pool; every other step is unconditional
  // on it (the checkout passes its credential setting and the environment step
  // its cache inputs; neither skips).
  for (const step of shard.steps.slice(1))
    assert.doesNotMatch(String(step.if ?? ''), /off-pool|BACKEND_QUEUE_RUNNER|runner\.environment|blacksmith/, step.name ?? step.uses);
  assert.equal(shard.container, undefined);
  assert.equal(shard.services, undefined);
  const shardText = rawJob(ciText, 'test', 'saml-multiworker');
  assert.doesNotMatch(shardText, /--privileged|privileged:|docker run|\/var\/run\/docker\.sock/);
  // Every remote action in the shard, its router and these composites is
  // pinned to a full commit, with the tag in a trailing comment.
  const allowedUnpinned = new Set();
  const sources = [
    rawJob(ciText, 'test', 'saml-multiworker'),
    rawJob(ciText, 'shard-runner', 'timings'),
    read('.github/actions/backend-test-packages/environment/action.yml'),
    read('.github/actions/backend-test-packages/action.yml'),
    read('.github/actions/backend-test-packages/lock-wheels/action.yml'),
  ];
  const unpinned = [];
  for (const text of sources)
    for (const [, ref, comment] of text.matchAll(/uses: (\S+)[ \t]*(#[^\n]*)?\n/g)) {
      if (ref.startsWith('./')) continue;
      if (!/@[0-9a-f]{40}$/.test(ref)) { unpinned.push(ref); continue; }
      // The repository's own EE action is pinned to a commit, not a release tag.
      if (ref.startsWith('future-agi/future-agi/')) continue;
      assert.match(comment ?? '', /^# v\d+(\.\d+)*$/, ref);
    }
  assert.ok(unpinned.every(ref => allowedUnpinned.has(ref)), unpinned.join(', '));
});

test('a change to any file these pins read starts the self-tests', () => {
  const harness = parse(read('.github/workflows/e2e-harness-selftest.yml'));
  for (const { paths } of [harness.on.pull_request, harness.on.push])
    for (const file of [ciFile, '.github/workflows/backend-queue-ci.yml', '.github/workflows/retarget-proof.yml',
      '.github/actions/backend-test-packages/action.yml', '.github/actions/backend-test-packages/environment/action.yml',
      '.github/actions/backend-test-packages/lock-wheels/action.yml'])
      assert.ok(paths.includes(file), file);
});

test('apt cache image identity: hosted still requires ImageVersion; only off-pool may derive it', () => {
  const action = parse(read('.github/actions/backend-test-packages/action.yml'));
  const step = action.runs.steps.find(s => s.id === 'image');
  assert.ok(step, 'image identity step');
  const dir = mkdtempSync(path.join(tmpdir(), 'image-id-'));
  try {
    const run = (env) => {
      const out = path.join(dir, `out-${Math.abs(JSON.stringify(env).length)}-${Object.keys(env).join('')}`);
      writeFileSync(out, '');
      const r = spawnSync('bash', ['-c', step.run], {
        env: { PATH: process.env.PATH, GITHUB_OUTPUT: out, ...env },
        encoding: 'utf8',
      });
      return { status: r.status, output: readFileSync(out, 'utf8') };
    };
    // Hosted: ImageVersion set => used verbatim, prefix irrelevant.
    assert.deepEqual(run({ ImageVersion: '20261201.1', KEY_PREFIX: '' }), { status: 0, output: 'version=20261201.1\n' });
    // Hosted without ImageVersion and without a prefix still fails, as before.
    assert.notEqual(run({ KEY_PREFIX: '' }).status, 0);
    // Off-pool (prefix set) without ImageVersion derives an offpool- identity.
    const off = run({ KEY_PREFIX: 'mq-bs-' });
    assert.equal(off.status, 0);
    assert.match(off.output, /^version=offpool-[a-z]+-[0-9.]+-\S+\n$/);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
