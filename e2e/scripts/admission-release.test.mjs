import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { parse } from 'yaml';

const workflow = parse(readFileSync(new URL('../../.github/workflows/admission.yml', import.meta.url), 'utf8'));
const steps = workflow.jobs.gate.steps;
const release = steps.find(step => step.id === 'release');
const gate = steps.find(step => step.id === 'gate');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const identify = new AsyncFunction('github', 'context', 'core', release.with.script);
const runGate = new AsyncFunction('github', 'context', 'core', 'process', 'require', gate.with.script);
const permissionRoute = 'GET /repos/{owner}/{repo}/collaborators/{username}/permission';
const compareRoute = 'GET /repos/{owner}/{repo}/compare/{basehead}';
const repository = { full_name: 'org/repo' };
const sha = 'abc12345'.repeat(5);
const validContext = () => ({
  repo: { owner: 'org', repo: 'repo' }, actor: 'event-sender',
  payload: { pull_request: {
    number: 1, author_association: 'CONTRIBUTOR', user: { login: 'release-author' },
    base: { ref: 'main', repo: repository }, head: { ref: 'release/dev-1.2_rc-3', sha, repo: repository },
    labels: [{ name: 'needs-admission' }],
  } },
});

async function classify({ context = validContext(), permission = 'write', comparison = { ahead_by: 0, status: 'identical' },
  errorRoute, permissionStatus = 200, compareStatus = 200 } = {}) {
  const calls = [], logs = [];
  const github = { async request(route, params) {
    const { owner, repo, username, basehead } = params;
    calls.push([route, owner, repo, username, basehead]);
    if (route === errorRoute) throw new Error('private error detail');
    if (route === permissionRoute) return { status: permissionStatus, data: { permission } };
    if (route === compareRoute) return { status: compareStatus, data: comparison };
    throw new Error('unrecognized route');
  } };
  const result = await identify(github, context, { info: line => logs.push(line) });
  assert.equal(logs.length, 1);
  assert.match(logs[0], result ? /passed/ : /failed/);
  assert.doesNotMatch(logs[0], /private error detail/);
  return { calls, result };
}

const permissionCall = [permissionRoute, 'org', 'repo', 'release-author', undefined];
const compareCall = [compareRoute, 'org', 'repo', undefined, `dev...${sha}`];
const both = [permissionCall, compareCall];
for (const permission of ['write', 'maintain', 'admin']) {
  for (const status of ['identical', 'behind']) {
    test(`admits a ${status} dev snapshot for a ${permission} author`, async () => {
      assert.deepEqual(await classify({ permission, comparison: { status, ahead_by: 0 } }), { result: true, calls: both });
    });
  }
}

for (const [name, change] of [
  ['fork', pr => { pr.head.repo = { full_name: 'other/repo' }; }],
  ['deleted head repo', pr => { pr.head.repo = null; }],
  ['missing repository names', pr => { pr.head.repo = {}; pr.base.repo = {}; }],
  ['release into dev', pr => { pr.base.ref = 'dev'; }],
  ['feature into main', pr => { pr.head.ref = 'feat/example'; }],
  ['injection-like branch characters', pr => { pr.head.ref = 'release/dev-$(fixture)'; }],
  ['missing author', pr => { delete pr.user; }],
  ['a branch instead of a head SHA', pr => { pr.head.sha = 'dev'; }],
]) {
  test(`refuses ${name} without API lookups`, async () => {
    const context = validContext();
    change(context.payload.pull_request);
    assert.deepEqual(await classify({ context }), { result: false, calls: [] });
  });
}

for (const permission of ['read', 'none', 'triage', 'unknown', null]) {
  test(`refuses permission ${permission} before comparing commits`, async () => {
    assert.deepEqual(await classify({ permission }), { result: false, calls: [permissionCall] });
  });
}
for (const [name, options, calls] of [
  ['permission lookup error', { errorRoute: permissionRoute }, [permissionCall]],
  ['compare lookup error', { errorRoute: compareRoute }, both],
  ['unexpected permission response', { permissionStatus: 202 }, [permissionCall]],
  ['unexpected compare response', { compareStatus: 202 }, both],
  ['unmerged head commit', { comparison: { ahead_by: 1, status: 'ahead' } }, both],
  ['missing ahead count', { comparison: { status: 'behind' } }, both],
  ['non-numeric ahead count', { comparison: { ahead_by: '0', status: 'identical' } }, both],
  ['unexpected comparison status', { comparison: { ahead_by: 0, status: 'diverged' } }, both],
  ['missing comparison status', { comparison: { ahead_by: 0 } }, both],
]) {
  test(`refuses ${name}`, async () => assert.deepEqual(await classify(options), { result: false, calls }));
}

// Exercise the consumer as well: a release must replace an old refusal, while
// a false or missing result must reach the original outside-contributor checks.
async function gateResult(releaseOutput, context = validContext()) {
  const seen = { diffReads: 0 };
  const issues = {
    listComments: async () => ({ data: [{ id: 5, body: '<!-- admission-gate -->old result' }] }),
    updateComment: async ({ body }) => { seen.comment = body; },
    removeLabel: async ({ name }) => { seen.removed = name; },
    addLabels: async ({ labels }) => { seen.labels = labels; },
  };
  const github = { rest: { issues, pulls: { listFiles() {} } }, paginate: async () => { seen.diffReads++; return []; } };
  const core = {
    info() {}, setOutput: (key, value) => { seen[key] = value; }, setFailed: reason => { seen.failure = reason; },
    summary: { addHeading() { return this; }, addRaw() { return this; }, write() {} },
  };
  await runGate(github, context, core, { env: { ...gate.env, RELEASE_PR: releaseOutput } }, () => ({}));
  return seen;
}

test('gate publishes an admitted verdict only on an affirmative release result', async () => {
  assert.ok(steps.indexOf(release) < steps.indexOf(gate));
  assert.equal(gate.env.RELEASE_PR, '${{ steps.release.outputs.result }}');
  const { result } = await classify();
  const accepted = await gateResult(String(result));
  assert.equal(accepted.verdict, 'admitted');
  assert.deepEqual(accepted.labels, ['admitted']);
  assert.equal(accepted.removed, 'needs-admission');
  assert.match(accepted.comment, /Admission check passed/);
  assert.equal(accepted.diffReads, 0);
  assert.equal(accepted.failure, undefined);
  const refused = await classify({ errorRoute: compareRoute });
  for (const output of [String(refused.result), undefined, 'unexpected']) {
    const seen = await gateResult(output);
    assert.equal(seen.diffReads, 1);
    assert.equal(seen.verdict, 'needs-admission');
    assert.equal(seen.failure, 'admission: needs-admission');
    assert.match(seen.comment, /No linked issue/);
    assert.match(seen.comment, /Targets `main`/);
    assert.match(seen.comment, /Branch name/);
  }
});

// Duplicate-Closes check: other open PRs closing the same issue are flagged unless this
// PR names them on a "Supersedes #N" line.
async function duplicateComment(body) {
  const context = validContext();
  Object.assign(context.payload.pull_request, { number: 501, body, base: { ref: 'dev', repo: repository }, head: { ref: 'fix/carrier', sha, repo: repository } });
  const items = [
    { number: 501, body: 'Closes #7' },
    { number: 620, body: 'Closes #7' },
    { number: 730, body: 'Fixes #7' },
  ];
  let comment;
  const github = {
    paginate: async () => [],
    rest: {
      pulls: { listFiles() {} },
      search: { issuesAndPullRequests: async () => ({ data: { items } }) },
      issues: {
        get: async () => ({ data: { labels: [{ name: 'accepted' }] } }),
        listComments: async () => ({ data: [] }),
        createComment: async ({ body: text }) => { comment = text; },
        removeLabel: async () => {},
        addLabels: async () => {},
      },
    },
  };
  const core = { info() {}, setOutput() {}, setFailed() {}, summary: { addHeading() { return this; }, addRaw() { return this; }, write() {} } };
  await runGate(github, context, core, { env: { ...gate.env, RELEASE_PR: 'false' } }, () => ({}));
  const line = comment.split('\n').find(l => l.includes('Other open PRs already reference #7'));
  if (!line) return null;
  assert.ok(line.includes('If yours supersedes them, add a `Supersedes #N` line; otherwise comment there instead of opening a parallel PR.'));
  return line.match(/#7: (.*?)\. If/)[1];
}

for (const [name, extra, flagged] of [
  ['no Supersedes line', '', '#620, #730'],
  ['one superseded PR', 'Supersedes #620', '#730'],
  ['a comma list', 'Supersedes #620, #730', null],
  ['an "and" list (only the first PR counts)', 'Supersedes #620 and #730', '#730'],
  ['separate lines', 'Supersedes #620\nSupersedes #730', null],
  ['an unrelated superseded PR', 'Supersedes #999', '#620, #730'],
  ['a mid-sentence mention', 'This supersedes #620 and #730.', '#620, #730'],
  ['a line inside an HTML comment', '<!--\nSupersedes #620\n-->', '#620, #730'],
  ['a line inside a code fence', '```\nSupersedes #620\n```', '#620, #730'],
  ['a line inside an unclosed code fence', '```\nSupersedes #620', '#620, #730'],
  ['a real line after a code fence', '```\nexample\n```\nSupersedes #620', '#730'],
]) {
  test(`duplicate check with ${name}`, async () => {
    assert.equal(await duplicateComment(`Closes #7\n${extra}\n`), flagged);
  });
}

for (const [permission, expectedRelease] of [['read', false], ['write', true]]) {
  test(`member skip leaves labels and comments untouched when release detection returns ${expectedRelease}`, async () => {
    const context = validContext();
    context.payload.pull_request.author_association = 'MEMBER';
    const { result } = await classify({ context, permission });
    assert.equal(result, expectedRelease);
    assert.deepEqual(await gateResult(String(result), context), { diffReads: 0, verdict: 'skip' });
  });
}
