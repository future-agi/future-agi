import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

// Exercise the actual github-script step with API doubles, like the release
// admission tests, without a checkout, network, or package install.
const workflow = readFileSync(new URL('../workflows/admission.yml', import.meta.url), 'utf8');
const step = workflow.split('\n        id: gate\n')[1];
const script = step.match(/\n          script: \|\n((?:            [^\n]*\n|\n)+)/)[1];
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const runGate = new AsyncFunction('github', 'context', 'core', 'process', 'require', script);

async function check(body, items = []) {
  const gets = [], searches = [];
  let comment, verdict, diffReads = 0;
  const github = {
    paginate: async () => { diffReads++; return []; },
    rest: {
      pulls: { listFiles() {} },
      issues: {
        get: async ({ issue_number }) => {
          gets.push(issue_number);
          return { data: { labels: [{ name: 'accepted' }] } };
        },
        listComments: async () => ({ data: [] }),
        createComment: async params => { comment = params.body; },
        addLabels() {},
      },
      search: { issuesAndPullRequests: async ({ q }) => {
        searches.push(Number(q.match(/"#(\d+)"/)[1]));
        return { data: { items } };
      } },
    },
  };
  const context = {
    repo: { owner: 'org', repo: 'repo' },
    payload: { pull_request: {
      number: 20, body, user: { login: 'contributor' }, labels: [], created_at: '2026-01-01T00:00:00Z',
      base: { ref: 'dev' }, head: { ref: 'fix/example' },
    } },
  };
  const core = {
    setFailed() {}, setOutput(key, value) { if (key === 'verdict') verdict = value; },
    summary: { addHeading() { return this; }, addRaw() { return this; }, write() {} },
  };
  const env = { BYPASS: '', POLICY_SINCE: '2026-09-04T00:00:00Z', SMALL_FIX_MAX_LINES: '50',
    SMALL_FIX_MAX_FILES: '3', LARGE_PR_LINES: '800' };
  await runGate(github, context, core, { env }, () => ({}));
  return { comment, verdict, diffReads, gets, searches };
}

test('body and line limits are inclusive; oversize bodies are refused before lookups', async () => {
  const row = 'Example text. Closes #1 '.padEnd(2048, 'x');
  const full = [row, ...Array(14).fill(row), row.slice(0, -15)].join('\n');
  assert.equal(full.length, 32768);
  assert.equal((await check(full)).verdict, 'admitted');
  for (const body of [row + 'x', full + 'x']) {
    const result = await check(body);
    assert.equal(result.verdict, 'needs-admission');
    assert.match(result.comment, /Shorten the PR body/);
    assert.equal(result.diffReads, 0);
    assert.deepEqual([result.gets, result.searches], [[], []]);
  }
});

test('ten distinct issue references are checked once each, regardless of spelling', async () => {
  const ten = Array.from({ length: 10 }, (_, i) => i + 1);
  const body = [...ten.map(n => `Closes #${n}`), 'FIXES #01', 'resolves #1'].join('\n');
  const result = await check(body);
  assert.deepEqual(result.gets, ten);
  assert.deepEqual(result.searches, ten);
  assert.doesNotMatch(result.comment, /at most 10/);

  const overflow = await check(body + '\nFixes #11');
  assert.equal(overflow.verdict, 'needs-admission');
  assert.match(overflow.comment, /at most 10/);
  assert.equal(overflow.diffReads, 0);
  assert.deepEqual([overflow.gets, overflow.searches], [[], []]);
});

test('duplicate evidence also requires a bounded, untruncated PR body', async () => {
  const result = await check('Closes #1', [
    { number: 30, body: 'resolves #1' },
    { number: 31, body: 'Fixes #1 '.padEnd(2049, 'x') },
  ]);
  assert.match(result.comment, /Other open PRs already reference #1: #30\./);
  assert.doesNotMatch(result.comment, /#31/);
});

test('benchmark values must be between two pipes on the same line', async () => {
  for (const row of ['| fast | 1.5 MS |', 'fast | 99% | measured', '| $ 2 | cost']) {
    assert.match((await check(row)).comment, /benchmark\/latency\/cost table/);
  }
  for (const row of ['99ms | a | b', '| cost | $2', '| 10ms\nnext line |', '| no data |']) {
    assert.doesNotMatch((await check(row)).comment, /benchmark\/latency\/cost table/);
  }
});
