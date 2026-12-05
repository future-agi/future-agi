import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { parse } from 'yaml';

const file = '.github/workflows/frontend-develop.yml';
const workflow = parse(readFileSync(new URL(`../../${file}`, import.meta.url), 'utf8'));
const { jobs } = workflow;
const workers = ['quality-and-tests', 'build-check'];
const landed = jobs.changes.steps.find(step => step.id === 'landed');
const filter = jobs.changes.steps.find(step => step.id === 'filter');
const verdict = jobs['frontend-develop-pass'];

test('only frontend quality, build, selection and verdict can run on a merge group', () => {
  assert.deepEqual(workflow.on.merge_group.types, ['checks_requested']);
  assert.equal(workflow.concurrency.group, "frontend-develop-${{ github.event_name }}-${{ github.event_name == 'pull_request' && github.ref || github.event.merge_group.head_sha || github.run_id }}");
  assert.equal(workflow.concurrency['cancel-in-progress'], "${{ github.event_name == 'pull_request' }}");
  const profiling = "github.event_name == 'workflow_dispatch' && inputs.profile_shards";
  const notDraft = "(github.event_name != 'pull_request' || !github.event.pull_request.draft)";
  assert.deepEqual(Object.fromEntries(Object.entries(jobs).map(([name, job]) => [name, job.if])), {
    changes: undefined,
    'quality-and-tests': `needs.changes.outputs.frontend == 'true' && ${notDraft}`,
    'build-check': `needs.changes.outputs.frontend == 'true' && ${notDraft}`,
    'frontend-develop-pass': '${{ always() }}',
    coverage: "github.event_name != 'pull_request' && github.event_name != 'merge_group'",
    'performance-tests': "github.event_name == 'pull_request'",
    'develop-summary': "always() && github.event_name != 'merge_group'",
    'profile-reference': profiling,
    'profile-shards': profiling,
    'verify-profile': '${{ !cancelled() && ' + profiling + ' }}',
  });
  for (const name of workers) assert.equal(jobs[name].needs, 'changes');
  for (const name of ['changes', ...workers]) {
    const checkout = jobs[name].steps.find(step => step.uses?.startsWith('actions/checkout@'));
    assert.equal(checkout.with.ref, '${{ github.event.merge_group.head_sha }}');
  }
  const queuePaths = [...filter.run.matchAll(/^\s*'([^']+)'\s*$/gm)].map(match => match[1]);
  assert.deepEqual(queuePaths, workflow.on.pull_request.paths);
  assert.deepEqual(queuePaths, workflow.on.push.paths);
  assert.equal(landed.if, "github.event_name == 'merge_group'");
  assert.equal(landed.with['result-encoding'], 'string');
  assert.equal(landed.with.retries, 3);
  assert.equal(filter.env.BASE_SHA, '${{ steps.landed.outputs.result }}');
  assert.equal(filter.env.HEAD_SHA, '${{ github.event.merge_group.head_sha }}');
  assert.equal(jobs.changes.outputs.frontend, '${{ steps.filter.outputs.frontend }}');
});

test('relevance follows the whole unlanded diff, not just the last queue entry', async t => {
  const dir = mkdtempSync(path.join(tmpdir(), 'frontend-queue-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const origin = path.join(dir, 'origin');
  mkdirSync(origin);
  const git = (...args) => execFileSync('git', ['-C', origin, ...args], { encoding: 'utf8' }).trim();
  function commit(name) {
    mkdirSync(path.dirname(path.join(origin, name)), { recursive: true });
    writeFileSync(path.join(origin, name), name);
    git('add', '--', name);
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false', 'commit', '-qm', name);
    return git('rev-parse', 'HEAD');
  }
  git('init', '-q', '-b', 'dev');
  const base = commit('README.md');
  git('switch', '-qc', 'queue');
  const earlier = commit('frontend/src/nested/view.jsx');
  git('branch', 'first', earlier);
  const combined = commit('futureagi/backend.py');
  const output = path.join(dir, 'output');
  const selectBase = Object.getPrototypeOf(async function () {}).constructor('github', 'context', landed.with.script);
  function resolveBase(head_sha, base_sha) {
    const repo = { owner: 'org', repo: 'repo' };
    return selectBase({ async request(route, params) {
      assert.equal(route, 'GET /repos/{owner}/{repo}/compare/{basehead}');
      assert.deepEqual(params, { ...repo, basehead: `dev...${head_sha}` });
      return { data: {
        base_commit: { sha: git('rev-parse', 'dev') },
        merge_base_commit: { sha: git('merge-base', 'dev', head_sha) },
      } };
    } }, { repo, payload: { merge_group: { head_sha, base_sha, base_ref: 'refs/heads/dev' } } });
  }
  async function expectPlan(ref, head_sha, base_sha, expected) {
    const landedSha = await resolveBase(head_sha, base_sha);
    const checkout = mkdtempSync(path.join(dir, 'candidate-'));
    execFileSync('git', ['clone', '--quiet', '--branch', ref, '--depth=1', `file://${origin}`, checkout]);
    writeFileSync(output, '');
    const result = spawnSync('bash', ['-c', filter.run], { cwd: checkout, encoding: 'utf8', env: {
      ...process.env, GITHUB_EVENT_NAME: 'merge_group', GITHUB_SHA: head_sha, HEAD_SHA: head_sha,
      BASE_SHA: landedSha, GITHUB_OUTPUT: output,
    } });
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, 'utf8').trim(), `frontend=${expected}`);
  }
  await expectPlan('first', earlier, base, true);       // Frontend change alone.
  await expectPlan('queue', combined, earlier, true);   // Backend entry behind an unlanded frontend entry.
  git('branch', '-f', 'dev', earlier);
  git('switch', '-q', 'dev');
  commit('frontend/landed-only.jsx');                  // Target tip moved beyond its merge base with the group.
  await expectPlan('queue', combined, earlier, false);  // Only the backend change is still unlanded.
  await assert.rejects(resolveBase(earlier, base), /Empty merge group: head already landed/);
  for (const event of ['push', 'pull_request', 'schedule', 'workflow_dispatch']) {
    writeFileSync(output, '');
    execFileSync('bash', ['-c', filter.run], { env: { ...process.env, GITHUB_EVENT_NAME: event, GITHUB_OUTPUT: output } });
    assert.equal(readFileSync(output, 'utf8').trim(), 'frontend=true');
  }

  const repo = { owner: 'org', repo: 'repo' };
  for (const base_ref of ['dev', 'refs/tags/dev']) {
    await assert.rejects(selectBase({}, { repo, payload: { merge_group: { head_sha: combined, base_ref } } }));
  }
  await assert.rejects(selectBase({ async request() { return { data: {} }; } }, {
    repo,
    payload: { merge_group: { head_sha: combined, base_ref: 'refs/heads/dev' } },
  }));

  const guardCheckout = mkdtempSync(path.join(dir, 'guard-candidate-'));
  execFileSync('git', ['clone', '--quiet', '--branch', 'queue', '--depth=1', `file://${origin}`, guardCheckout]);
  for (const env of [
    { BASE_SHA: '', GITHUB_SHA: combined },
    { BASE_SHA: 'HEAD', GITHUB_SHA: combined },
    { BASE_SHA: '0'.repeat(40), GITHUB_SHA: combined },
    { BASE_SHA: base, GITHUB_SHA: earlier },
  ]) {
    writeFileSync(output, '');
    const result = spawnSync('bash', ['-c', filter.run], { cwd: guardCheckout, encoding: 'utf8', env: {
      ...process.env, GITHUB_EVENT_NAME: 'merge_group', HEAD_SHA: combined, GITHUB_OUTPUT: output, ...env,
    } });
    assert.notEqual(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, 'utf8'), '');
  }
});

test('the aggregate accepts successful work or a gate-directed skip only', () => {
  assert.deepEqual(verdict.needs, ['changes', ...workers]);
  assert.deepEqual(verdict.steps[0].env, {
    CHANGES: '${{ needs.changes.result }}', FRONTEND: '${{ needs.changes.outputs.frontend }}',
    QUALITY: '${{ needs.quality-and-tests.result }}', BUILD: '${{ needs.build-check.result }}',
  });
  for (const [changes, frontend, quality, build, expected] of [
    ['success', 'true', 'success', 'success', 0], ['success', 'false', 'skipped', 'skipped', 0],
    ['success', 'true', 'skipped', 'skipped', 1], ['success', 'true', 'failure', 'success', 1],
    ['success', 'true', 'success', 'cancelled', 1], ['failure', '', 'skipped', 'skipped', 1],
    ['cancelled', 'false', 'skipped', 'skipped', 1], ['success', 'false', 'success', 'skipped', 1],
  ]) {
    const result = spawnSync('bash', ['-c', verdict.steps[0].run], { encoding: 'utf8', env: {
      ...process.env, CHANGES: changes, FRONTEND: frontend, QUALITY: quality, BUILD: build,
    } });
    assert.equal(result.status, expected, result.stdout);
  }
});
