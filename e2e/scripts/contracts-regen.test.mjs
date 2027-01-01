import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { parse } from 'yaml';

const read = file => readFileSync(new URL(`../../${file}`, import.meta.url), 'utf8');
const file = '.github/workflows/contracts-regen.yml';
const source = read(file);
const workflow = parse(source);
const { jobs } = workflow;
const contracts = parse(read('.github/workflows/api-contracts.yml'));
const resolve = jobs.resolve;
const regen = jobs.regenerate;
const validate = resolve.steps.find(step => step.id === 'branch');
const lookup = resolve.steps.find(step => step.id === 'sha');
const patch = regen.steps.find(step => step.id === 'patch');
const allSteps = Object.values(jobs).flatMap(job => job.steps);

function tempDir(t, prefix) {
  const dir = mkdtempSync(path.join(tmpdir(), prefix));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function gitIn(dir) {
  return (...args) => execFileSync('git', ['-C', dir, ...args], { encoding: 'utf8' }).trim();
}

function commitAll(git, message) {
  git('add', '-A');
  git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgSign=false', 'commit', '-qm', message);
  return git('rev-parse', 'HEAD');
}

function writeFiles(root, files) {
  for (const [name, content] of Object.entries(files)) {
    mkdirSync(path.dirname(path.join(root, name)), { recursive: true });
    writeFileSync(path.join(root, name), content);
  }
}

test('runs only on a manual dispatch naming a branch', () => {
  assert.deepEqual(Object.keys(workflow.on), ['workflow_dispatch']);
  assert.deepEqual(Object.keys(workflow.on.workflow_dispatch.inputs), ['branch']);
  const { branch } = workflow.on.workflow_dispatch.inputs;
  assert.equal(branch.required, true);
  assert.equal(branch.type, 'string');
  assert.equal(workflow.concurrency.group, 'contracts-regen-${{ inputs.branch }}');
  assert.equal(workflow.concurrency['cancel-in-progress'], false);
});

test('read-only: no write scope, push, gh call or extra token anywhere', () => {
  assert.deepEqual(workflow.permissions, {});
  for (const [name, job] of Object.entries(jobs)) {
    assert.deepEqual(job.permissions, { contents: 'read' }, name);
    assert.ok(Number.isInteger(job['timeout-minutes']) && job['timeout-minutes'] > 0, name);
  }
  assert.equal(resolve['timeout-minutes'], 5);
  assert.ok(regen['timeout-minutes'] <= 60);
  // Raw text, comments included, so no write path hides anywhere.
  assert.doesNotMatch(source, /:\s*write\b|write-all/);
  assert.doesNotMatch(source, /\bgit\s+push\b|--push\b/);
  assert.doesNotMatch(source, /(^|[\s"'`;|&(])gh\s/m);
  assert.doesNotMatch(source, /github\.token|GITHUB_TOKEN|pull_request_target|workflow_run/);
  assert.deepEqual([...new Set([...source.matchAll(/secrets\.(\w+)/g)].map(match => match[1]))], ['EE_REPO_READ_TOKEN']);
  const requireToken = regen.steps.find(step => step.name === 'Require private EE checkout token');
  const ee = regen.steps.find(step => step.uses?.includes('/.github/actions/checkout-ee@'));
  assert.deepEqual(allSteps.filter(step => JSON.stringify(step).includes('secrets.')), [requireToken, ee]);
  for (const step of allSteps.filter(step => step.uses?.startsWith('actions/checkout@'))) {
    assert.equal(step.with['persist-credentials'], false);
  }
  // Inputs reach shell scripts through env only, never by interpolation.
  for (const step of allSteps.filter(step => step.run)) assert.ok(!step.run.includes('${{'), step.name);
});

test('the commit checked out is the one resolved from refs/heads', () => {
  assert.deepEqual(regen.needs, 'resolve');
  assert.equal(resolve.outputs.sha, '${{ steps.sha.outputs.sha }}');
  assert.equal(validate.env.BRANCH, '${{ inputs.branch }}');
  assert.equal(lookup.env.BRANCH, '${{ steps.branch.outputs.branch }}');
  assert.ok(resolve.steps.indexOf(validate) < resolve.steps.indexOf(lookup));
  const checkouts = regen.steps.filter(step => step.uses?.startsWith('actions/checkout@'));
  assert.equal(checkouts.length, 1);
  assert.equal(checkouts[0].with.ref, '${{ needs.resolve.outputs.sha }}');
  assert.equal(regen.env.EE_REPO_BRANCH, '${{ needs.resolve.outputs.branch }}');
});

test('the EE checkout and artifact upload use the same pins as api-contracts.yml', () => {
  const contractSteps = Object.values(contracts.jobs).flatMap(job => job.steps || []);
  const pinOf = (steps, match) => [...new Set(steps.filter(step => step.uses?.includes(match)).map(step => step.uses))];
  const eePin = pinOf(contractSteps, '/.github/actions/checkout-ee@');
  assert.equal(eePin.length, 1);
  assert.match(eePin[0], /@[a-f0-9]{40}$/);
  assert.deepEqual(pinOf(allSteps, '/.github/actions/checkout-ee@'), eePin);
  const uploadPin = pinOf(contractSteps, 'actions/upload-artifact@');
  assert.equal(uploadPin.length, 1);
  assert.deepEqual(pinOf(allSteps, 'actions/upload-artifact@'), uploadPin);
  const ee = regen.steps.find(step => step.uses === eePin[0]);
  assert.equal(ee.with.token, '${{ secrets.EE_REPO_READ_TOKEN }}');
  assert.equal(ee.with.branch, '${{ env.EE_REPO_BRANCH }}');
  assert.equal(ee.with['base-ref'], '${{ env.EE_BASE_REF }}');
});

test('one artifact named for the commit, holding the patch and its summary', () => {
  const uploads = allSteps.filter(step => step.uses?.startsWith('actions/upload-artifact@'));
  assert.equal(uploads.length, 1);
  assert.equal(uploads[0].with.name, 'contracts-regen-${{ needs.resolve.outputs.sha12 }}');
  assert.equal(uploads[0].with['if-no-files-found'], 'error');
  assert.deepEqual(uploads[0].with.path.trim().split('\n'), [
    '${{ runner.temp }}/contracts-regen/contracts.patch',
    '${{ runner.temp }}/contracts-regen/summary.txt',
  ]);
  assert.equal(uploads[0].if, undefined);
  assert.ok(regen.steps.indexOf(patch) < regen.steps.indexOf(uploads[0]));
});

test('no step restores or saves a dependency cache in the dispatch ref scope', () => {
  // The run's cache scope is the dispatch ref (normally dev) while it runs the
  // branch's code, so a saved cache would let that code seed dev's caches.
  for (const step of allSteps.filter(step => step.uses?.startsWith('actions/setup-node@'))) {
    assert.equal(step.with?.cache, undefined, step.name);
    assert.equal(step.with?.['cache-dependency-path'], undefined, step.name);
  }
  for (const step of allSteps.filter(step => step.uses?.startsWith('actions/setup-python@'))) {
    assert.equal(step.with?.cache, undefined, step.name);
  }
  const uvSteps = allSteps.filter(step => step.uses?.startsWith('astral-sh/setup-uv@'));
  assert.ok(uvSteps.length > 0);
  for (const step of uvSteps) assert.equal(step.with?.['enable-cache'], false, step.name);
  assert.deepEqual(allSteps.filter(step => step.uses?.startsWith('actions/cache')), []);
});

test('the patch pathspec covers what api-contracts.yml collects and every contracts:generate output', () => {
  // Pathspecs in api-contracts.yml are relative to each job's working directory.
  const collected = (jobName, stepName) => {
    const job = contracts.jobs[jobName];
    const step = job.steps.find(candidate => candidate.name === stepName);
    const cwd = step['working-directory'] || job.defaults.run['working-directory'];
    const line = step.run.split('\n').find(text => text.includes('git diff --binary'));
    const specs = line.slice(line.indexOf(' -- ') + 4, line.indexOf(' >')).trim().split(/\s+/);
    return specs.map(spec => spec.replace(/^'(.*)'$/, '$1')).map(spec => {
      const magic = spec.match(/^:\([^)]*\)/)?.[0] || '';
      return magic + path.posix.normalize(path.posix.join(cwd, spec.slice(magic.length)));
    });
  };
  const expected = [
    ...collected('backend-contracts', 'Collect regenerated backend contracts'),
    ...collected('frontend-contracts', 'Collect regenerated frontend contracts'),
  ];
  assert.ok(expected.length > 0);
  const regenSpecs = [...patch.run.matchAll(/^\s*'([^']+)'\s*$/gm)].map(match => match[1]);
  assert.equal(new Set(regenSpecs).size, regenSpecs.length);
  for (const spec of expected) assert.ok(regenSpecs.includes(spec), spec);
  assert.equal(patch['working-directory'], '.');

  // Every tracked file the contracts:generate scripts write must reach the
  // patch, or contracts:check stays red after the patch is applied. A new
  // generator fails the script list check until its outputs are listed here.
  const pkg = JSON.parse(read('frontend/package.json'));
  const scripts = [...pkg.scripts['contracts:generate'].matchAll(/node scripts\/(\S+)/g)].map(match => match[1]);
  assert.deepEqual(scripts, [
    'generate-filter-contract.mjs',
    'generate-api-surface-contract.mjs',
    'generate-openapi-contract.mjs',
    'generate-openapi-client.mjs',
    'generate-management-api-contract-debt.mjs',
    'generate-runtime-management-api-contract-debt.mjs',
  ]);
  const outputs = [
    'frontend/src/api/contracts/filter-contract.generated.js',
    'futureagi/tracer/contracts/filter_contract.json',
    'frontend/src/api/contracts/api-surface.generated.js',
    'frontend/src/api/contracts/openapi-contract.generated.js',
    'frontend/src/api/contracts/read-query-routes.generated.ts',
    'frontend/src/api/contracts/strict-body.generated.js',
    'frontend/src/generated/api-contracts/api.ts',
    'frontend/src/generated/api-contracts/api.zod.ts',
    'frontend/src/generated/api-contracts/api.schemas.ts',
    'api_contracts/openapi/management-api-contract-debt.generated.json',
    'api_contracts/openapi/runtime-management-api-contract-debt.generated.json',
  ];
  const escape = text => text.replace(/[.+?^${}()|[\]\\]/g, '\\$&');
  const globToRegExp = glob => new RegExp(`^${glob.split(/(\*\*\/|\*)/).map(part => {
    if (part === '**/') return '(?:.*/)?';
    if (part === '*') return '[^/]*';
    return escape(part);
  }).join('')}$`);
  const matches = (spec, name) => {
    if (spec.startsWith(':(glob)')) return globToRegExp(spec.slice(':(glob)'.length)).test(name);
    if (spec.endsWith('/')) return name.startsWith(spec);
    return name === spec;
  };
  for (const name of outputs) assert.ok(regenSpecs.some(spec => matches(spec, name)), name);
  // No pathspec beyond the collected paths and the generator outputs.
  for (const spec of regenSpecs) {
    assert.ok(expected.includes(spec) || outputs.some(name => matches(spec, name)), spec);
  }
});

test('only a plain branch name of this repository is accepted', t => {
  const dir = tempDir(t, 'contracts-regen-branch-');
  const output = path.join(dir, 'output');
  const run = branch => {
    writeFileSync(output, '');
    return spawnSync('bash', ['-c', validate.run], {
      env: { ...process.env, BRANCH: branch, GITHUB_OUTPUT: output }, encoding: 'utf8',
    });
  };
  for (const branch of ['dev', 'feature/contracts-regen', 'release/v1.2.3', 'fix_some-thing.2']) {
    const result = run(branch);
    assert.equal(result.status, 0, `${branch}: ${result.stdout}${result.stderr}`);
    assert.equal(readFileSync(output, 'utf8'), `branch=${branch}\n`);
  }
  for (const branch of [
    '', 'a'.repeat(201), 'HEAD',
    '7c108cc2f00dfeed7c108cc2f00dfeed7c108cc2', '7c108cc2', 'DEADBEEF',
    'refs/pull/1/head', 'refs/heads/dev', 'refs/tags/v1',
    'a..b', '..', 'dev/../main',
    '-dev', '--upload-pack=touch', '-',
    // Release PRs pair EE through the release pointer, which this run lacks.
    'release-please--branches--main', 'release-please--branches--dev--components--x',
    'dev branch', 'dev~1', 'dev^', 'dev:main', 'dev@{1}', 'dev\nmain', 'dev*',
    'feature//x', 'feature/', '/feature', '.hidden', 'feature/.x', 'x.lock',
  ]) {
    const result = run(branch);
    assert.notEqual(result.status, 0, JSON.stringify(branch));
    assert.equal(readFileSync(output, 'utf8'), '', JSON.stringify(branch));
  }
});

test('the branch resolves to its exact refs/heads commit, never a PR ref', t => {
  const dir = tempDir(t, 'contracts-regen-origin-');
  const origin = path.join(dir, 'org', 'repo.git');
  mkdirSync(origin, { recursive: true });
  const git = gitIn(origin);
  git('init', '-q');
  writeFiles(origin, { 'a.txt': 'a' });
  const branchHead = commitAll(git, 'a');
  git('branch', 'feature/x');
  writeFiles(origin, { 'b.txt': 'b' });
  const prOnly = commitAll(git, 'b');
  git('update-ref', 'refs/pull/1/head', prOnly);
  // ls-remote matches pattern tails; these refs end in refs/heads/<name> too.
  git('update-ref', 'refs/pull/9/refs/heads/only-in-pull', prOnly);
  git('update-ref', 'refs/heads/nested/refs/heads/feature/x', prOnly);
  const output = path.join(dir, 'output');
  const run = branch => {
    writeFileSync(output, '');
    return spawnSync('bash', ['-c', lookup.run], { encoding: 'utf8', env: {
      ...process.env, BRANCH: branch, GIT_TERMINAL_PROMPT: '0', GITHUB_OUTPUT: output,
      GITHUB_SERVER_URL: `file://${dir}`, GITHUB_REPOSITORY: 'org/repo',
    } });
  };
  const result = run('feature/x');
  assert.equal(result.status, 0, result.stderr);
  assert.equal(readFileSync(output, 'utf8'), `sha=${branchHead}\nsha12=${branchHead.slice(0, 12)}\n`);
  for (const branch of ['only-in-pull', 'missing', 'feature']) {
    assert.notEqual(run(branch).status, 0, branch);
    assert.equal(readFileSync(output, 'utf8'), '', branch);
  }
});

test('the patch carries generated paths only, including new files, and applies cleanly', t => {
  const dir = tempDir(t, 'contracts-regen-patch-');
  const work = path.join(dir, 'work');
  const clean = path.join(dir, 'clean');
  mkdirSync(work);
  const git = gitIn(work);
  git('init', '-q');
  const generated = {
    'api_contracts/openapi/swagger.json': '{"v":1}\n',
    'futureagi/mcp_server/catalog/tools.generated.json': '[1]\n',
    'frontend/src/generated/a.js': 'a1\n',
    'frontend/src/generated/logo.bin': Buffer.from([0, 1, 2, 255]),
    'frontend/src/api/x.generated.js': 'x1\n',
    'api_contracts/openapi/management-api-contract-debt.generated.json': '{"m":1}\n',
    'api_contracts/openapi/runtime-management-api-contract-debt.generated.json': '{"r":1}\n',
    'futureagi/tracer/contracts/filter_contract.json': '{"f":1}\n',
  };
  const other = {
    '.gitignore': 'futureagi/ee/cloud/\n',
    'api_contracts/openapi/other.json': '{}\n',
    'futureagi/tracer/contracts/other.json': '{}\n',
    'frontend/src/api/plain.js': 'p1\n',
    'futureagi/other.py': 'o1\n',
  };
  writeFiles(work, { ...generated, ...other });
  const sha = commitAll(git, 'base');
  execFileSync('git', ['clone', '--quiet', `file://${work}`, clean]);

  const runPatch = cwd => {
    const temp = path.join(cwd, '..', `tmp-${path.basename(cwd)}`);
    mkdirSync(temp, { recursive: true });
    const summary = path.join(temp, 'step-summary.md');
    const result = spawnSync('bash', ['-c', patch.run], { cwd, encoding: 'utf8', env: {
      ...process.env, RUNNER_TEMP: temp, GITHUB_STEP_SUMMARY: summary, BRANCH: 'feature/x', SHA: sha,
    } });
    assert.equal(result.status, 0, result.stderr);
    const out = path.join(temp, 'contracts-regen');
    return {
      patchFile: path.join(out, 'contracts.patch'),
      patchText: readFileSync(path.join(out, 'contracts.patch'), 'utf8'),
      summaryText: readFileSync(path.join(out, 'summary.txt'), 'utf8'),
      stepSummary: readFileSync(summary, 'utf8'),
    };
  };

  // Nothing regenerated: an empty patch and a summary that says so.
  const unchanged = runPatch(clean);
  assert.equal(unchanged.patchText, '');
  assert.match(unchanged.summaryText, /already current/);

  const changed = {
    'api_contracts/openapi/swagger.json': '{"v":2}\n',
    'futureagi/mcp_server/catalog/tools.generated.json': '[2]\n',
    'frontend/src/generated/a.js': 'a2\n',
    'frontend/src/generated/logo.bin': Buffer.from([0, 9, 9, 255, 0]),
    'frontend/src/api/x.generated.js': 'x2\n',
    'frontend/src/api/new.generated.js': 'new\n',
    'frontend/src/generated/nested/new.js': 'nested\n',
    'api_contracts/openapi/management-api-contract-debt.generated.json': '{"m":2}\n',
    'api_contracts/openapi/runtime-management-api-contract-debt.generated.json': '{"r":2}\n',
    'futureagi/tracer/contracts/filter_contract.json': '{"f":2}\n',
  };
  writeFiles(work, {
    ...changed,
    'api_contracts/openapi/other.json': '{"changed":true}\n',
    'futureagi/tracer/contracts/other.json': '{"changed":true}\n',
    'frontend/src/api/plain.js': 'p2\n',
    'frontend/src/api/untracked.js': 'u\n',
    'futureagi/other.py': 'o2\n',
    // The EE checkout is ignored and must never reach the patch.
    'futureagi/ee/cloud/secret.py': 'private\n',
    'futureagi/ee/cloud/frontend/src/generated/leak.generated.json': 'private\n',
  });
  const { patchFile, patchText, summaryText, stepSummary } = runPatch(work);
  const headers = [...patchText.matchAll(/^diff --git a\/(\S+) b\/\S+$/gm)].map(match => match[1]).sort();
  assert.deepEqual(headers, Object.keys(changed).sort());
  assert.doesNotMatch(patchText, /private|futureagi\/ee\//);
  assert.match(patchText, /^GIT binary patch$/m);
  assert.ok(summaryText.includes(`feature/x at ${sha}`));
  for (const name of Object.keys(changed)) assert.ok(summaryText.includes(name), name);
  assert.ok(stepSummary.includes(summaryText.trim()));

  const applied = spawnSync('git', ['-C', clean, 'apply', patchFile], { encoding: 'utf8' });
  assert.equal(applied.status, 0, applied.stderr);
  for (const [name, content] of Object.entries(changed)) {
    assert.deepEqual(readFileSync(path.join(clean, name)), Buffer.from(content), name);
  }
  for (const [name, content] of Object.entries(other)) {
    assert.equal(readFileSync(path.join(clean, name), 'utf8'), content, name);
  }
});

test('the harness self-test runs when this workflow changes', () => {
  const harness = parse(read('.github/workflows/e2e-harness-selftest.yml'));
  for (const { paths } of [harness.on.pull_request, harness.on.push]) assert.ok(paths.includes(file));
});
