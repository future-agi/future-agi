import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { parse } from 'yaml';

const file = '.github/workflows/api-contracts.yml';
const source = readFileSync(new URL(`../../${file}`, import.meta.url), 'utf8');
const workflow = parse(source);
const { jobs } = workflow;
const filter = jobs.changes.steps.find(step => step.id === 'filter');
const landed = jobs.changes.steps.find(step => step.id === 'landed');
const queue = jobs.changes.steps.find(step => step.id === 'queue');
const provenance = jobs.changes.steps.find(step => step.name === 'Verify merge group provenance');
const workers = ['frontend-contracts', 'backend-contracts'];

test('every PR reports and relevant queue candidates use EE from the queue target', () => {
  assert.deepEqual(workflow.on.merge_group.types, ['checks_requested']);
  assert.deepEqual(workflow.on.pull_request, { types: ['opened', 'synchronize', 'reopened'] });
  const queuePaths = [...filter.run.matchAll(/^\s*'([^']+)'\s*$/gm)].map(match => match[1]);
  assert.deepEqual(queuePaths, workflow.on.push.paths);
  // Both merge groups and internal PRs decide relevance against the resolved merge base.
  const strict = jobs.changes.steps.find(step => step.id === 'strict');
  assert.equal(filter.env.BASE_SHA, '${{ steps.landed.outputs.result }}');
  assert.equal(strict.env.BASE_SHA, '${{ steps.landed.outputs.result }}');
  assert.equal(
    landed.if,
    "github.event_name == 'merge_group' || (github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository)",
  );
  assert.equal(landed.with['result-encoding'], 'string');
  assert.equal(landed.with.retries, 3);
  assert.equal(provenance.with.retries, 3);
  assert.ok(jobs.changes.steps.indexOf(landed) < jobs.changes.steps.indexOf(filter));
  assert.equal(filter.env.HEAD_SHA, '${{ github.event.pull_request.head.sha || github.event.merge_group.head_sha }}');
  assert.equal(filter.env.PR_HEAD_REPO, '${{ github.event.pull_request.head.repo.full_name }}');
  assert.equal(jobs.changes.outputs.contracts, '${{ steps.filter.outputs.contracts }}');
  assert.equal(jobs.changes.outputs.queue_target, '${{ steps.queue.outputs.target }}');
  assert.equal(queue.if, "github.event_name == 'merge_group'");
  assert.equal(queue.env.BASE_REF, '${{ github.event.merge_group.base_ref }}');
  assert.equal(provenance.if, "github.event_name == 'merge_group' && steps.filter.outputs.contracts == 'true'");
  assert.ok(jobs.changes.steps.indexOf(provenance) > jobs.changes.steps.indexOf(filter));
  assert.notEqual(provenance['continue-on-error'], true);
  for (const name of workers) {
    const job = jobs[name];
    assert.equal(job.needs, 'changes');
    assert.equal(job.if, "needs.changes.outputs.contracts == 'true'");
    assert.equal(job.env.EE_REPO_READ_TOKEN, undefined);
    assert.equal(job.env.EE_REPO_BRANCH, "${{ needs.changes.outputs.queue_target || github.head_ref || github.ref_name }}");
    assert.equal(job.env.EE_BASE_REF, "${{ needs.changes.outputs.queue_target || github.base_ref || 'dev' }}");
    const requireToken = job.steps.find(step => step.name === 'Require private EE checkout token');
    assert.equal(requireToken.env.EE_REPO_READ_TOKEN, '${{ secrets.EE_REPO_READ_TOKEN }}');
    const ee = job.steps.find(step => step.uses?.includes('/.github/actions/checkout-ee@'));
    assert.match(ee.uses, /@[a-f0-9]{40}$/);
    assert.equal(ee.if, undefined);
    assert.deepEqual(job.steps.filter(step => JSON.stringify(step).includes('secrets.EE_REPO_READ_TOKEN')), [requireToken, ee]);
    assert.equal(ee.with.token, '${{ secrets.EE_REPO_READ_TOKEN }}');
    assert.equal(ee.with.branch, '${{ env.EE_REPO_BRANCH }}');
    assert.equal(ee.with['base-ref'], '${{ env.EE_BASE_REF }}');
  }
});

test('queue diff ignores docs alone but checks a serializer from an earlier queued change', t => {
  const dir = mkdtempSync(path.join(tmpdir(), 'contract-queue-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const origin = path.join(dir, 'origin');
  const checkout = path.join(dir, 'candidate');
  const output = path.join(dir, 'outputs');
  mkdirSync(origin);
  const git = (...args) => execFileSync('git', ['-C', origin, ...args], { encoding: 'utf8' }).trim();
  function commit(name, content) {
    mkdirSync(path.dirname(path.join(origin, name)), { recursive: true });
    writeFileSync(path.join(origin, name), content);
    git('add', '--', name);
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false', 'commit', '-qm', name);
    return git('rev-parse', 'HEAD');
  }
  git('init', '-q');
  const base = commit(file, source);
  const serializer = commit('futureagi/accounts/serializers/nested/view.py', 'contract');
  const combined = commit('README.md', 'docs');
  execFileSync('git', ['clone', '--quiet', '--depth=1', `file://${origin}`, checkout]);
  function plan(baseSha, env = {}) {
    writeFileSync(output, '');
    return spawnSync('bash', ['-c', filter.run], { cwd: checkout, encoding: 'utf8', env: {
      ...process.env, GITHUB_EVENT_NAME: 'merge_group', GITHUB_REPOSITORY: 'org/repo',
      PR_HEAD_REPO: 'org/repo', BASE_SHA: baseSha, HEAD_SHA: combined, GITHUB_SHA: combined,
      GITHUB_OUTPUT: output, ...env,
    } });
  }
  function expectPlan(baseSha, env, expected) {
    const result = plan(baseSha, env);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(output, 'utf8').trim(), `contracts=${expected}`);
  }
  // Start shallow. A serializer in an earlier entry matters unless already on the base.
  expectPlan(base, {}, true);
  expectPlan(serializer, {}, false);
  for (const invalidBase of ['', 'HEAD', '0'.repeat(40)]) {
    assert.notEqual(plan(invalidBase).status, 0);
    assert.equal(readFileSync(output, 'utf8'), '');
  }
  assert.notEqual(plan(base, { GITHUB_SHA: serializer }).status, 0);

  // GITHUB_SHA on a PR is its test merge commit, not its head.
  const pr = { GITHUB_EVENT_NAME: 'pull_request', GITHUB_SHA: 'different' };
  expectPlan(base, pr, true);
  expectPlan(serializer, pr, false);
  expectPlan(base, { ...pr, PR_HEAD_REPO: 'fork/repo' }, false);
  for (const event of ['push', 'workflow_dispatch']) {
    expectPlan('', { GITHUB_EVENT_NAME: event, HEAD_SHA: '' }, true);
  }
});

test('the landed base is the merge base for merge groups and pull requests', async () => {
  const run = Object.getPrototypeOf(async function () {}).constructor('github', 'context', landed.with.script);
  const repo = { owner: 'org', repo: 'repo' };
  const landedSha = 'a'.repeat(40);
  const groupHead = 'b'.repeat(40);
  const prBase = 'c'.repeat(40);
  const prHead = 'd'.repeat(40);
  const github = (expectedBasehead, mergeBase = landedSha) => ({
    async request(route, params) {
      // Only the literal compare route exists, so a wrong method or route fails here.
      assert.equal(route, 'GET /repos/{owner}/{repo}/compare/{basehead}');
      assert.deepEqual([params.owner, params.repo, params.basehead, params.per_page], ['org', 'repo', expectedBasehead, 1]);
      return { data: mergeBase ? { merge_base_commit: { sha: mergeBase } } : {} };
    },
  });
  const groupCtx = base_ref => ({ repo, payload: { merge_group: { head_sha: groupHead, base_sha: 'e'.repeat(40), base_ref } } });
  assert.equal(await run(github(`dev...${groupHead}`), groupCtx('refs/heads/dev')), landedSha);
  await assert.rejects(run(github(`dev...${groupHead}`, null), groupCtx('refs/heads/dev')), /Cannot resolve landed base/);
  await assert.rejects(run(github(`dev...${groupHead}`, 'not-a-sha'), groupCtx('refs/heads/dev')), /Invalid landed base/);
  await assert.rejects(run(github(`dev...${groupHead}`, groupHead), groupCtx('refs/heads/dev')), /Empty merge group: head already landed/);
  for (const ref of ['dev', 'refs/tags/dev', 'refs/heads/']) {
    await assert.rejects(run(github(`dev...${groupHead}`), groupCtx(ref)), /Invalid merge group target ref/);
  }

  const prCtx = (base, head) => ({ repo, payload: { pull_request: { base: { sha: base }, head: { sha: head } } } });
  assert.equal(await run(github(`${prBase}...${prHead}`), prCtx(prBase, prHead)), landedSha);
  // An empty PR (head already on base) returns the merge base so filter reports contracts=false.
  assert.equal(await run(github(`${prBase}...${prHead}`, prHead), prCtx(prBase, prHead)), prHead);
  await assert.rejects(run(github(`${prBase}...${prHead}`), prCtx('bad', prHead)), /Invalid pull request base or head SHA/);
});

test('queue refs must be valid target branches', t => {
  const dir = mkdtempSync(path.join(tmpdir(), 'contract-target-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const output = path.join(dir, 'output');
  const run = ref => spawnSync('bash', ['-e', '-c', queue.run], {
    env: { ...process.env, BASE_REF: ref, GITHUB_OUTPUT: output }, encoding: 'utf8',
  });
  const valid = run('refs/heads/release/next');
  assert.equal(valid.status, 0, valid.stderr);
  assert.equal(readFileSync(output, 'utf8').trim(), 'target=release/next');
  for (const ref of ['dev', 'refs/tags/dev', 'refs/heads/dev..next']) assert.notEqual(run(ref).status, 0);
});

test('private checkout requires a unique internal PR head for every merge in the landed queue chain', async () => {
  const run = Object.getPrototypeOf(async function () {}).constructor('github', 'context', provenance.with.script);
  const repo = 'org/repo';
  const landedBase = 'landed';
  const ctx = (head_sha = 'member-3', base_sha = 'member-2') => ({ repo: { owner: 'org', repo: 'repo' }, payload: {
    merge_group: { head_sha, base_sha, base_ref: 'refs/heads/dev' },
    repository: { full_name: repo },
  } });
  const pr = (sha, fullName = repo) => ({
    headRefOid: sha, headRepository: { nameWithOwner: fullName },
    baseRefName: 'dev', baseRepository: { nameWithOwner: repo },
  });
  const chain = {
    'member-3': ['member-2', 'pr3'],
    'member-2': ['member-1', 'pr2'],
    'member-1': [landedBase, 'pr1'],
  };
  const validPulls = { pr1: [pr('pr1')], pr2: [pr('pr2')], pr3: [pr('pr3')] };
  // A pulls entry of null stands for a sha that is not a commit; totals
  // override the reported totalCount to stand for a truncated page.
  async function verify({ links = chain, pulls = validPulls, totals = {}, failGraphql = false, head_sha, base_sha } = {}) {
    const routes = [];
    const batches = [];
    await run({
      // Only these literal routes exist on the fake, so a call the real client would
      // send elsewhere (a wrong method or route) fails here as it would 404 in the queue.
      // There is no paginate: the per-member REST PR lookup is gone.
      async request(route, params) {
        routes.push(route);
        assert.equal(params.owner, 'org');
        assert.equal(params.repo, 'repo');
        if (route === 'GET /repos/{owner}/{repo}/compare/{basehead}') {
          assert.equal(params.basehead, `dev...${head_sha || 'member-3'}`);
          return { data: { merge_base_commit: { sha: landedBase } } };
        }
        if (route === 'GET /repos/{owner}/{repo}/commits/{ref}') {
          const parents = links[params.ref];
          if (!parents) throw new Error(`missing fixture commit ${params.ref}`);
          return { data: { sha: params.ref, parents: parents.map(sha => ({ sha })) } };
        }
        throw new Error(`unexpected route ${route}`);
      },
      async graphql(query, { owner, name, ...shas }) {
        assert.deepEqual([owner, name], ['org', 'repo']);
        if (failGraphql) throw new Error('GraphQL request failed');
        const keys = Object.keys(shas);
        batches.push(keys.length);
        assert.ok(keys.length >= 1 && keys.length <= 50);
        assert.match(query, /repository\(owner: \$owner, name: \$name\)/);
        const repository = {};
        keys.forEach((key, index) => {
          assert.equal(key, `s${index}`);
          // Each sha is a typed variable; none is written into the query text.
          assert.ok(query.includes(`$${key}: GitObjectID!`));
          assert.ok(query.includes(`m${index}: object(oid: $${key})`));
          assert.ok(!query.includes(shas[key]));
          const nodes = pulls[shas[key]];
          repository[`m${index}`] = nodes === null ? null : {
            associatedPullRequests: { totalCount: totals[shas[key]] ?? (nodes || []).length, nodes: nodes || [] },
          };
        });
        return { repository };
      },
    }, ctx(head_sha, base_sha));
    assert.equal(routes[0], 'GET /repos/{owner}/{repo}/compare/{basehead}');
    return batches;
  }

  // The merge_group base is the entry ahead, so all earlier members are checked.
  assert.deepEqual(await verify(), [3]);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [pr('pr1', 'fork/repo')] } }), /unique same-repository PR/);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [pr('stale')] } }), /unique same-repository PR/);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [{ ...pr('pr1'), headRepository: null }] } }), /unique same-repository PR/);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [] } }), /unique same-repository PR/);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [pr('pr1'), pr('pr1')] } }), /unique same-repository PR/);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [{ ...pr('pr1'), baseRefName: 'main' }] } }), /unique same-repository PR/);
  await assert.rejects(verify({ pulls: { ...validPulls, pr1: [{ ...pr('pr1'), baseRepository: { nameWithOwner: 'fork/repo' } }] } }), /unique same-repository PR/);
  await assert.rejects(verify({ base_sha: 'not-on-chain' }), /not on the landed first-parent chain/);
  await assert.rejects(verify({ links: { ...chain, 'member-1': ['root', 'pr1'], root: [] } }), /Cannot identify merge group member/);
  // A sha that is not a commit, a truncated PR list, or a failed query fails closed.
  await assert.rejects(verify({ pulls: { ...validPulls, pr2: null } }), /Cannot list the PRs for pr2/);
  await assert.rejects(verify({ totals: { pr2: 101 } }), /Cannot list the PRs for pr2/);
  await assert.rejects(verify({ failGraphql: true }), /GraphQL request failed/);

  const longChain = length => Object.fromEntries(Array.from({ length }, (_, index) => [
    `member-${index}`,
    [index === 0 ? landedBase : `member-${index - 1}`, `pr${index}`],
  ]));
  const longPulls = length => Object.fromEntries(Array.from({ length }, (_, index) => [`pr${index}`, [pr(`pr${index}`)]]));
  // A deep queue (66 entries were seen) passes, in one query per 50 members.
  assert.deepEqual(
    await verify({ links: longChain(66), pulls: longPulls(66), head_sha: 'member-65', base_sha: 'member-64' }),
    [50, 16],
  );
  assert.deepEqual(
    await verify({ links: longChain(100), pulls: longPulls(100), head_sha: 'member-99', base_sha: 'member-98' }),
    [50, 50],
  );
  // A bad member in the second batch still fails the group.
  await assert.rejects(
    verify({ links: longChain(66), pulls: { ...longPulls(66), pr3: [] }, head_sha: 'member-65', base_sha: 'member-64' }),
    /unique same-repository PR for pr3/,
  );
  await assert.rejects(
    verify({ links: longChain(101), pulls: longPulls(101), head_sha: 'member-100', base_sha: 'member-99' }),
    /exceeds 100 members/,
  );

  assert.deepEqual(
    await verify({ links: { only: [landedBase, 'pr-only'] }, pulls: { 'pr-only': [pr('pr-only')] }, head_sha: 'only', base_sha: landedBase }),
    [1],
  );
});

test('a timed-out uv sync gets one bounded retry in the queue, and a retried env must import', t => {
  const step = jobs['backend-contracts'].steps.find(s => s.name === 'Install backend dependencies');
  const sync = 'uv sync --frozen --all-extras';
  const check = 'uv run --no-sync python -I -c import django';
  // The step limit stays above two syncs and the check, each with its kill grace.
  const bounds = [...step.run.matchAll(/timeout -k (\d+) (\d+) /g)].map(m => Number(m[1]) + Number(m[2]));
  assert.deepEqual(bounds, [510, 510, 70]);
  assert.ok(bounds.reduce((sum, seconds) => sum + seconds, 0) < step['timeout-minutes'] * 60);

  const dir = mkdtempSync(path.join(tmpdir(), 'contract-uv-sync-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const bin = path.join(dir, 'bin');
  mkdirSync(bin);
  const calls = path.join(dir, 'calls');
  const codes = path.join(dir, 'codes');
  // Stand-ins: timeout insists on a kill grace and runs the command; uv records
  // its arguments and exits with the next code from the codes file (0 when none).
  writeFileSync(path.join(bin, 'timeout'), [
    '#!/bin/sh',
    '[ "$1" = -k ] && [ -n "$2" ] || { echo "timeout without -k" >> "$CALLS"; exit 125; }',
    'shift 3',
    'exec "$@"',
    '',
  ].join('\n'), { mode: 0o755 });
  writeFileSync(path.join(bin, 'uv'), [
    '#!/bin/sh',
    'echo "uv $*" >> "$CALLS"',
    'code=$(head -n 1 "$CODES")',
    'sed -i.bak 1d "$CODES"',
    'exit "${code:-0}"',
    '',
  ].join('\n'), { mode: 0o755 });
  const run = (event, ...exits) => {
    writeFileSync(calls, '');
    writeFileSync(codes, exits.map(code => `${code}\n`).join(''));
    // No shell: is set, so GitHub runs the step as bash -e.
    const result = spawnSync('bash', ['-e', '-c', step.run], { encoding: 'utf8', env: {
      ...process.env, PATH: `${bin}:${process.env.PATH}`, EVENT: event, CALLS: calls, CODES: codes,
    } });
    return { status: result.status, calls: readFileSync(calls, 'utf8').trim().split('\n'), stdout: result.stdout };
  };
  const expectRun = (event, exits, status, expected) => {
    const result = run(event, ...exits);
    assert.equal(result.status, status, `${event} ${exits}`);
    assert.deepEqual(result.calls, expected, `${event} ${exits}`);
    return result;
  };
  // A first sync that finishes is not retried or checked, on any event.
  for (const event of ['pull_request', 'merge_group']) expectRun(event, [0], 0, [sync]);
  // Outside the queue a timeout fails at once.
  for (const event of ['pull_request', 'push', '']) expectRun(event, [124], 124, [sync]);
  // Only a timeout is retried: other failures and a kill after the grace are not.
  for (const exit of [1, 2, 137]) expectRun('merge_group', [exit], exit, [sync]);
  // A retry that succeeds must prove the environment imports.
  const retried = expectRun('merge_group', [124, 0, 0], 0, [sync, sync, check]);
  assert.match(retried.stdout, /::warning::uv sync did not finish within 8 min/);
  for (const exit of [1, 124]) {
    const broken = expectRun('merge_group', [124, 0, exit], exit, [sync, sync, check]);
    assert.match(broken.stdout, /::error::the retried uv sync exited 0 but Django does not import/);
  }
  // A failed retry fails the job without the check and without a third try.
  for (const exit of [1, 124, 137]) expectRun('merge_group', [124, exit], exit, [sync, sync]);
});

test('the final check accepts only successful work or an intentional skip', () => {
  const verdict = jobs['contracts-pass'];
  assert.equal(verdict.if, '${{ always() }}');
  assert.deepEqual(verdict.needs, ['changes', ...workers, 'fork-openapi']);
  for (const [changes, contracts, frontend, backend, expected] of [
    ['success', 'false', 'skipped', 'skipped', 0], ['success', 'true', 'success', 'success', 0],
    ['success', 'true', 'success', 'skipped', 1], ['success', 'true', 'failure', 'success', 1],
    ['success', 'true', 'success', 'cancelled', 1], ['failure', '', 'skipped', 'skipped', 1],
  ]) {
    const result = spawnSync('bash', ['-c', verdict.steps[0].run], { env: {
      ...process.env, FORK: 'skipped', CHANGES: changes, CONTRACTS: contracts, FRONTEND: frontend, BACKEND: backend,
    } });
    assert.equal(result.status, expected, result.stdout.toString());
  }
});

test('both generated and committed Swagger go through the public API gate on dev', () => {
  for (const name of ['backend-contracts', 'fork-openapi']) {
    const { steps } = jobs[name];
    const check = steps.findIndex(step => step.run?.includes('check-changes.sh'));
    const generate = steps.findIndex(step => step.run?.includes('node generate.mjs'));
    assert.ok(generate >= 0 && check > generate, name);
    assert.match(steps[check].if, /github.base_ref == 'dev'/);
    assert.match(steps[check].env.DEV_SHA, /pull_request.base.sha/);
    if (name === 'backend-contracts') {
      assert.match(steps[check].run, /base="\$DEV_SHA"/);
      assert.match(steps[check].run, /git rev-parse HEAD\^1/);
      assert.match(steps[check].run.trimEnd(), /check-changes\.sh "\$base"$/);
    } else {
      assert.match(steps[check].run.trimEnd(), /check-changes\.sh "\$DEV_SHA"$/);
    }
    assert.ok(!steps[check]['continue-on-error']);
  }
  const fork = jobs['fork-openapi'].steps;
  const head = fork.find(step => step.with?.ref === '${{ github.event.pull_request.head.sha }}');
  assert.equal(head.with['fetch-depth'], 0);
  assert.equal(head.with['persist-credentials'], false);
});

test('fork validation is read-only and a failed client build blocks the aggregate', () => {
  const fork = jobs['fork-openapi'];
  assert.equal(fork.permissions.contents, 'read');
  assert.doesNotMatch(JSON.stringify(fork), /secrets\.|checkout-ee/);
  const build = fork.steps.find(step => step.name === 'Convert the committed Swagger and build a Go client');
  assert.match(build.run, /node --test generate.test.mjs/);
  assert.match(build.run, /node generate.mjs\n/);
  assert.match(build.run, /bash check-go.sh/);
  const run = jobs['contracts-pass'].steps[0].run;
  for (const [FORK, expected] of [['success', 0], ['failure', 1], ['cancelled', 1]]) {
    const env = { ...process.env, CHANGES: 'success', CONTRACTS: 'false', FRONTEND: 'skipped', BACKEND: 'skipped', FORK };
    assert.equal(spawnSync('bash', ['-c', run], { env }).status, expected);
  }
});

test('a stale backend schema regenerates the frontend contracts in the same run', t => {
  const backend = jobs['backend-contracts'];
  const regen = jobs['frontend-contracts-regen'];
  const generate = backend.steps.find(step => step.id === 'swagger');
  const check = backend.steps.find(step => step.name === 'Check generated Swagger schema');
  assert.match(check.run, /git diff --exit-code api_contracts\/openapi\/swagger\.json/);
  assert.equal(check.env.STRICT_CONTRACT_CHECK, '${{ needs.changes.outputs.strict_swagger_check }}');
  const mcpCheck = backend.steps.find(step => step.name === 'Check generated MCP tool manifest');
  assert.equal(mcpCheck.env.STRICT_CONTRACT_CHECK, '${{ needs.changes.outputs.strict_mcp_check }}');
  assert.equal(backend.steps.indexOf(check), backend.steps.indexOf(generate) + 1);
  // openapi.json is generated from the regenerated Swagger, never committed or
  // diffed, and published as an artifact after both drift checks.
  assert.doesNotMatch(check.run, /openapi\.json/);
  const convert = backend.steps.find(step => step.name === 'Generate OpenAPI 3.0 and compile the client');
  assert.match(convert.run, /node generate.mjs/);
  assert.match(convert.run, /bash check-go.sh/);
  assert.ok(backend.steps.indexOf(convert) > backend.steps.indexOf(mcpCheck));
  const publish = backend.steps[backend.steps.indexOf(convert) + 1];
  assert.match(publish.uses, /^actions\/upload-artifact@[0-9a-f]{40}$/);
  assert.equal(publish.with.name, 'openapi-v3');
  assert.equal(publish.with.path, 'api_contracts/openapi/openapi.json');
  assert.equal(backend.outputs.swagger_stale, '${{ steps.swagger.outputs.stale }}');

  // Both steps, in order, against a stand-in generator that writes GENERATED.
  const dir = mkdtempSync(path.join(tmpdir(), 'contract-swagger-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const repo = path.join(dir, 'repo');
  mkdirSync(path.join(repo, 'scripts'), { recursive: true });
  mkdirSync(path.join(repo, 'api_contracts', 'openapi'), { recursive: true });
  writeFileSync(path.join(repo, 'api_contracts', 'openapi', 'swagger.json'), '{"old":true}\n');
  writeFileSync(
    path.join(repo, 'scripts', 'generate-openapi-schema.sh'),
    '#!/usr/bin/env bash\nprintf "%s\\n" "$GENERATED" > api_contracts/openapi/swagger.json\n',
    { mode: 0o755 },
  );
  const git = (...args) => execFileSync('git', ['-C', repo, ...args], { encoding: 'utf8' });
  git('init', '-q');
  git('add', '.');
  git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false', 'commit', '-qm', 'base');
  const runCheck = (generated, name) => {
    const temp = path.join(dir, name);
    mkdirSync(temp);
    const output = path.join(temp, 'output');
    writeFileSync(output, '');
    const env = { ...process.env, GENERATED: generated, RUNNER_TEMP: temp, GITHUB_OUTPUT: output };
    const step = run => spawnSync('bash', ['-eo', 'pipefail', '-c', run], { cwd: repo, encoding: 'utf8', env });
    const generation = step(generate.run);
    assert.equal(generation.status, 0, generation.stderr);
    const result = step(check.run);
    git('checkout', '--', 'api_contracts');
    const copy = path.join(temp, 'swagger.json');
    return {
      status: result.status,
      output: readFileSync(output, 'utf8'),
      copied: existsSync(copy) ? readFileSync(copy, 'utf8') : null,
    };
  };
  // Up to date: passes, says nothing, hands nothing on.
  assert.deepEqual(runCheck('{"old":true}', 'fresh'), { status: 0, output: '', copied: null });
  // Stale: still fails, and hands the regenerated schema to the regen job.
  assert.deepEqual(runCheck('{"new":true}', 'stale'), { status: 1, output: 'stale=true\n', copied: '{"new":true}\n' });

  // The backend job publishes that schema only for a same-repository PR.
  const upload = backend.steps.find(step => step.with?.name === 'regenerated-swagger');
  assert.equal(upload.if, "failure() && steps.swagger.outputs.stale == 'true' && github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository");
  assert.equal(upload.with.path, '${{ runner.temp }}/swagger.json');
  assert.ok(backend.steps.indexOf(upload) > backend.steps.indexOf(check));

  // The regen job runs only then, after the backend job, and never decides the verdict.
  assert.deepEqual(regen.needs, ['changes', 'backend-contracts']);
  assert.equal(regen.if, "always() && needs.backend-contracts.result == 'failure' && needs.backend-contracts.outputs.swagger_stale == 'true' && github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository");
  assert.ok(!jobs['contracts-pass'].needs.includes('frontend-contracts-regen'));
  const download = regen.steps.find(step => step.uses?.startsWith('actions/download-artifact@'));
  assert.match(download.uses, /@[a-f0-9]{40} *$/);
  assert.equal(download.with.name, 'regenerated-swagger');

  // Same EE checkout and token handling as the frontend worker.
  const frontend = jobs['frontend-contracts'];
  assert.deepEqual(regen.env, frontend.env);
  const requireToken = regen.steps.find(step => step.name === 'Require private EE checkout token');
  const ee = regen.steps.find(step => step.uses?.includes('/.github/actions/checkout-ee@'));
  assert.deepEqual(regen.steps.filter(step => JSON.stringify(step).includes('secrets.EE_REPO_READ_TOKEN')), [requireToken, ee]);
  assert.equal(ee.uses, frontend.steps.find(step => step.uses?.includes('/.github/actions/checkout-ee@')).uses);

  // Its patch holds the same generated paths as the frontend worker's, never the schema or EE.
  const pathspec = step => step.run.match(/git diff --binary -- (.*) >/)[1];
  const regenerate = regen.steps.find(step => step.name === 'Regenerate frontend contracts from the regenerated schema');
  assert.equal(pathspec(regenerate), pathspec(frontend.steps.find(step => step.name === 'Collect regenerated frontend contracts')));
  assert.ok(regen.steps.indexOf(download) < regen.steps.indexOf(regenerate));
  // A failed generation fails the job instead of publishing an empty patch.
  assert.doesNotMatch(regenerate.run, /contracts:generate[^\n]*\|\| true/);
  assert.match(regenerate.run, /if ! yarn contracts:generate [^\n]*; then\n[^\n]*::error::[^\n]*\n\s*exit 1/);
});

test("pure backend PRs targeting dev relax committed-contract drift while swagger and mcp checks stay independently strict", t => {
  const strict = jobs.changes.steps.find(step => step.id === "strict");
  assert.ok(strict, "missing id: strict step in changes job");
  assert.equal(jobs.changes.outputs.strict_contract_check, "${{ steps.strict.outputs.strict || 'true' }}");
  assert.equal(jobs.changes.outputs.strict_swagger_check, "${{ steps.strict.outputs.strict_swagger || 'true' }}");
  assert.equal(jobs.changes.outputs.strict_mcp_check, "${{ steps.strict.outputs.strict_mcp || 'true' }}");

  const dir = mkdtempSync(path.join(tmpdir(), "contract-strict-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const runGit = (...args) => execFileSync("git", args, { cwd: dir, encoding: "utf8" }).trim();
  runGit("init", "-q");
  runGit("config", "user.email", "test@example.com");
  runGit("config", "user.name", "Test");
  mkdirSync(path.join(dir, "futureagi/accounts/views"), { recursive: true });
  mkdirSync(path.join(dir, "futureagi/mcp_server/catalog"), { recursive: true });
  mkdirSync(path.join(dir, "api_contracts/openapi"), { recursive: true });
  writeFileSync(path.join(dir, "futureagi/accounts/views/demo.py"), "x = 1\n");
  writeFileSync(path.join(dir, "futureagi/mcp_server/catalog/tools.yaml"), "tools: []\n");
  writeFileSync(path.join(dir, "api_contracts/openapi/swagger.json"), "{}\n");
  runGit("add", ".");
  runGit("commit", "-q", "-m", "base");
  const baseSha = runGit("rev-parse", "HEAD");

  writeFileSync(path.join(dir, "futureagi/accounts/views/demo.py"), "x = 2\n");
  runGit("commit", "-q", "-am", "backend only");
  const backendOnlySha = runGit("rev-parse", "HEAD");

  runGit("checkout", "-q", "-b", "mcp-only", baseSha);
  writeFileSync(path.join(dir, "futureagi/mcp_server/catalog/tools.yaml"), "tools: [a]\n");
  runGit("commit", "-q", "-am", "mcp catalog only");
  const mcpOnlySha = runGit("rev-parse", "HEAD");

  runGit("checkout", "-q", "-b", "swagger-only", baseSha);
  writeFileSync(path.join(dir, "api_contracts/openapi/swagger.json"), "{\"v\":2}\n");
  runGit("commit", "-q", "-am", "touches swagger");
  const contractSha = runGit("rev-parse", "HEAD");

  // Advance dev on swagger.json after backendOnlySha branched; merge-base diff must stay relaxed.
  runGit("checkout", "-q", "-b", "dev-moved", baseSha);
  writeFileSync(path.join(dir, "api_contracts/openapi/swagger.json"), "{\"v\":99}\n");
  runGit("commit", "-q", "-am", "dev syncs swagger after PR branched");
  const devMovedSha = runGit("rev-parse", "HEAD");
  const resolvedMergeBase = runGit("merge-base", devMovedSha, backendOnlySha);
  assert.equal(resolvedMergeBase, baseSha);

  const runStrict = (eventName, baseRef, headSha, compareBaseSha = baseSha) => {
    const out = path.join(dir, `out-${eventName}-${baseRef}-${compareBaseSha.slice(0, 7)}-${headSha.slice(0, 7)}`);
    writeFileSync(out, "");
    const res = spawnSync("bash", ["-c", strict.run], {
      cwd: dir,
      encoding: "utf8",
      env: {
        ...process.env,
        GITHUB_EVENT_NAME: eventName,
        BASE_REF: baseRef,
        BASE_SHA: compareBaseSha,
        HEAD_SHA: headSha,
        GITHUB_OUTPUT: out,
      },
    });
    assert.equal(res.status, 0, res.stderr);
    return Object.fromEntries(
      readFileSync(out, "utf8")
        .trim()
        .split("\n")
        .map(line => line.split("=")),
    );
  };

  assert.deepEqual(runStrict("pull_request", "dev", backendOnlySha, resolvedMergeBase), {
    strict: "false",
    strict_swagger: "false",
    strict_mcp: "false",
  });
  // Contrast: comparing against the moved dev tip would falsely trip strict_swagger.
  assert.deepEqual(runStrict("pull_request", "dev", backendOnlySha, devMovedSha), {
    strict: "true",
    strict_swagger: "true",
    strict_mcp: "false",
  });
  assert.deepEqual(runStrict("pull_request", "dev", mcpOnlySha), {
    strict: "true",
    strict_swagger: "false",
    strict_mcp: "true",
  });
  assert.deepEqual(runStrict("pull_request", "dev", contractSha), {
    strict: "true",
    strict_swagger: "true",
    strict_mcp: "false",
  });
  assert.deepEqual(runStrict("pull_request", "main", backendOnlySha), {
    strict: "true",
    strict_swagger: "true",
    strict_mcp: "true",
  });
  assert.deepEqual(runStrict("merge_group", "dev", backendOnlySha), {
    strict: "true",
    strict_swagger: "true",
    strict_mcp: "true",
  });
});

test("api-contracts-sync.yml runs serialized on push to dev with pinned EE checkout and minimal permissions", () => {
  const syncPath = ".github/workflows/api-contracts-sync.yml";
  const syncSource = readFileSync(new URL(`../../${syncPath}`, import.meta.url), "utf8");
  const syncWf = parse(syncSource);
  assert.deepEqual(syncWf.on.push.branches, ["dev"]);
  assert.equal(syncWf.concurrency.group, "api-contracts-sync-dev");
  assert.equal(syncWf.concurrency["cancel-in-progress"], false);
  assert.deepEqual(syncWf.permissions, { contents: "read" });
  assert.deepEqual(syncWf.jobs.sync.permissions, { contents: "write", "pull-requests": "write" });
  const apiEe = jobs["backend-contracts"].steps.find(step => step.uses?.includes("/.github/actions/checkout-ee@"));
  const syncEe = syncWf.jobs.sync.steps.find(step => step.uses?.includes("/.github/actions/checkout-ee@"));
  assert.equal(syncEe.uses, apiEe.uses);
  for (const step of syncWf.jobs.sync.steps) {
    if (typeof step.run === "string") {
      assert.doesNotMatch(step.run, /\$\{\{/, `unsafe expression interpolation in step ${step.name}`);
    }
  }
});
