import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { errorFeedLegSpecs, errorFeedSpecWeight, errorFeedSpecWeights, findUnrecognizedErrorFeedStackGuards, listEntitledErrorFeedSpecs } from '../lib/shard.ts';
import { legManifest, reconcile, sanitizedFailure, wholeManifest } from './error-feed-receipt.mjs';

const manifest = { 'one.spec.ts': ['CASE'] };
const pass = { status: 'passed', retry: 0, duration: 17, attachments: ['private'] };
const report = (...results) => ({ suites: [{ suites: [{ specs: [{ file: 'one.spec.ts',
  id: 'pw-id', title: 'CASE: example', tests: [{ expectedStatus: 'passed', results }] }] }] }] });

test('only one observed pass of every independently listed case counts', () => {
  const receipt = (ran, listed = report()) => reconcile(manifest, ['one.spec.ts'], listed, ran);
  assert.deepEqual(receipt(report(pass)), { parity: true,
    cases: [{ id: 'CASE', listed: 1, status: 'passed', duration_ms: 17 }] });
  const duplicate = { suites: [...report(pass).suites, ...report(pass).suites] };
  for (const ran of [{}, report(), duplicate, report(pass, pass), report({ ...pass, retry: 1 }),
    report({ ...pass, status: 'skipped' }), report({ ...pass, status: 'failed' })]) {
    assert.equal(receipt(ran).parity, false);
  }
  assert.equal(receipt(report(pass), {}).parity, false);
  assert.equal(receipt(report(pass), duplicate).parity, false);
  assert.equal(reconcile({}, [], {}, {}).parity, false);
  const renamed = report(pass);
  renamed.suites[0].suites[0].specs[0].id = 'another-pw-id';
  assert.equal(receipt(renamed).parity, false);
});

// Keep the minimum coverage even if a spec and its manifest entry are deleted together.
test('the checked-in manifest covers all entitled specs and required case IDs', () => {
  const pinned = JSON.parse(readFileSync(new URL('../error-feed-cases.json', import.meta.url), 'utf8'));
  assert.deepEqual(listEntitledErrorFeedSpecs(), Object.keys(pinned).sort());
  const required = ['ESC-E2E-001', 'ESC-E2E-002', 'ESC-E2E-003', 'ESC-E2E-004', 'ESC-E2E-005',
    'ESC-E2E-006', 'ESC-E2E-007', 'ESC-E2E-008', 'ESC-E2E-009', 'SOURCE-PREFLIGHT',
    'SOURCE-PUBLICATION', 'SOURCE-SESSION'];
  const ids = new Set(Object.values(pinned).flat());
  for (const id of required) assert.ok(ids.has(id), `Missing required case ${id}`);
});

test('even matching green reports cannot hide an omitted or deleted entitled spec', t => {
  const dir = mkdtempSync(join(tmpdir(), 'error-feed-inventory-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const flow = 'flows/error-feed/one.spec.ts', harness = 'harness/nested/other.spec.ts';
  for (const folder of ['flows/error-feed', 'harness/nested']) mkdirSync(join(dir, folder), { recursive: true });
  writeFileSync(join(dir, flow), "import { test } from '../../lib/error-feed-fixtures';");
  writeFileSync(join(dir, harness), "test.skip(process.env.E2E_STACK !== 'error-feed', 'requires entitled stack');");
  writeFileSync(join(dir, 'harness/ordinary.spec.ts'), "import { validateErrorFeedProfile } from '../lib/error-feed-harness';");
  const green = report(pass);
  green.suites[0].suites[0].specs[0].file = flow;
  const check = pinned => reconcile(pinned, listEntitledErrorFeedSpecs(dir), green, green).parity;
  assert.deepEqual(listEntitledErrorFeedSpecs(dir), [flow, harness]);
  assert.equal(check({ [flow]: ['CASE'] }), false); // manifest omitted the harness
  unlinkSync(join(dir, harness));
  assert.equal(check({ [flow]: ['CASE'] }), true);
  unlinkSync(join(dir, flow));
  assert.equal(check({ [flow]: ['CASE'] }), false); // manifest still names a deleted spec
});

// CI runs the suite in this many legs (e2e-ci.yml error-feed matrix); shard.test.mjs pins the workflow to it.
const LEGS = 3;

test('the legs split the real entitled specs: each once, none empty, in any count', () => {
  const all = listEntitledErrorFeedSpecs();
  // Empty, not undefined: inside a CI leg the default reads that leg's E2E_ERROR_FEED_LEG.
  assert.deepEqual(errorFeedLegSpecs(''), all);
  assert.deepEqual(errorFeedLegSpecs('1/1'), all);
  for (const total of [2, LEGS, 4]) {
    const legs = Array.from({ length: total }, (_, i) => errorFeedLegSpecs(`${i + 1}/${total}`));
    assert.ok(legs.every(leg => leg.length > 0), `${total} legs`);
    assert.deepEqual(legs.flat().sort(), all, `${total} legs`);
    assert.equal(new Set(legs.flat()).size, all.length, `${total} legs`);
  }
});

test('every case of the checked-in manifest lands on exactly one leg', () => {
  const pinned = JSON.parse(readFileSync(new URL('../error-feed-cases.json', import.meta.url), 'utf8'));
  assert.equal(wholeManifest(pinned, listEntitledErrorFeedSpecs()), true);
  const ids = Array.from({ length: LEGS }, (_, i) => legManifest(pinned, errorFeedLegSpecs(`${i + 1}/${LEGS}`)))
    .flatMap(slice => Object.values(slice).flat());
  assert.deepEqual(ids.sort(), Object.values(pinned).flat().sort());
});

test('a spec weighs its setTimeout budgets, or the default when it sets none', () => {
  assert.equal(errorFeedSpecWeight("test('A', async () => { test.setTimeout(1_200_000); });"), 1_200_000);
  assert.equal(errorFeedSpecWeight('test.setTimeout(360_000);\ntest.setTimeout( 360000 );'), 720_000);
  assert.equal(errorFeedSpecWeight("test('A', async () => {});"), 120_000);
  assert.equal(errorFeedSpecWeight('test.setTimeout(budget);'), 120_000);
});

test('the plan is a function of the specs on disk, weighted by their budgets', t => {
  const dir = mkdtempSync(join(tmpdir(), 'error-feed-legs-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(join(dir, 'flows/error-feed'), { recursive: true });
  mkdirSync(join(dir, 'harness'), { recursive: true });
  const spec = budget => `import { test } from '../../lib/error-feed-fixtures';\ntest.setTimeout(${budget});`;
  writeFileSync(join(dir, 'flows/error-feed/long.spec.ts'), spec('1_440_000'));
  for (const name of ['a', 'b', 'c']) writeFileSync(join(dir, `flows/error-feed/${name}.spec.ts`), spec('400_000'));
  writeFileSync(join(dir, 'harness/source.spec.ts'), "test.skip(process.env.E2E_STACK !== 'error-feed', 'entitled');");
  const legs = [1, 2].map(index => errorFeedLegSpecs(`${index}/2`, dir));
  // The long spec fills one leg; the three short ones and the default-weight harness share the other.
  assert.deepEqual(legs, [['flows/error-feed/long.spec.ts'],
    ['flows/error-feed/a.spec.ts', 'flows/error-feed/b.spec.ts', 'flows/error-feed/c.spec.ts', 'harness/source.spec.ts']]);
  assert.throws(() => errorFeedLegSpecs('6/6', dir), /has no spec files/);
  assert.throws(() => errorFeedLegSpecs('0/2', dir), /E2E_SHARD must be k\/N/);
});

// The same five specs as above: by budget the long spec fills one leg.
function weighedSpecs(t, durations) {
  const dir = mkdtempSync(join(tmpdir(), 'error-feed-weights-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  mkdirSync(join(dir, 'flows/error-feed'), { recursive: true });
  mkdirSync(join(dir, 'harness'), { recursive: true });
  const spec = budget => `import { test } from '../../lib/error-feed-fixtures';\ntest.setTimeout(${budget});`;
  writeFileSync(join(dir, 'flows/error-feed/long.spec.ts'), spec('1_440_000'));
  for (const name of ['a', 'b', 'c']) writeFileSync(join(dir, `flows/error-feed/${name}.spec.ts`), spec('400_000'));
  writeFileSync(join(dir, 'harness/source.spec.ts'), "test.skip(process.env.E2E_STACK !== 'error-feed', 'entitled');");
  if (durations !== undefined) {
    writeFileSync(join(dir, '.error-feed-durations.json'),
      typeof durations === 'string' ? durations : JSON.stringify(durations));
  }
  return dir;
}
const BY_BUDGET = [['flows/error-feed/long.spec.ts'],
  ['flows/error-feed/a.spec.ts', 'flows/error-feed/b.spec.ts', 'flows/error-feed/c.spec.ts', 'harness/source.spec.ts']];

test('recorded seconds, not budgets, weigh the legs when the durations file has them', t => {
  const durations = { 'flows/error-feed/a.spec.ts': 100, 'flows/error-feed/b.spec.ts': 100,
    'flows/error-feed/c.spec.ts': 100, 'flows/error-feed/long.spec.ts': 10, 'harness/source.spec.ts': 10 };
  const dir = weighedSpecs(t, durations);
  assert.deepEqual(errorFeedSpecWeights(listEntitledErrorFeedSpecs(dir), dir), durations);
  // Longest first to the least loaded leg: a, b, c, then the two 10 s specs.
  assert.deepEqual([1, 2].map(index => errorFeedLegSpecs(`${index}/2`, dir)), [
    ['flows/error-feed/a.spec.ts', 'flows/error-feed/c.spec.ts'],
    ['flows/error-feed/b.spec.ts', 'flows/error-feed/long.spec.ts', 'harness/source.spec.ts']]);
  assert.throws(() => errorFeedLegSpecs('6/6', dir), /has no spec files/);
});

test('without a record for any entitled spec, every spec weighs its budget', t => {
  // No file, an empty one, or one naming only other specs: the budget split, never mixed units.
  for (const durations of [undefined, {}, { 'flows/error-feed/gone.spec.ts': 500 },
    { 'flows/error-feed/a.spec.ts': 0 }]) {
    const dir = weighedSpecs(t, durations);
    assert.equal(errorFeedSpecWeights(listEntitledErrorFeedSpecs(dir), dir)['flows/error-feed/long.spec.ts'],
      1_440_000, JSON.stringify(durations));
    assert.deepEqual([1, 2].map(index => errorFeedLegSpecs(`${index}/2`, dir)), BY_BUDGET,
      JSON.stringify(durations));
  }
  // A durations file that is not an object of spec to seconds fails instead of falling back.
  const broken = weighedSpecs(t, '[1, 2]');
  assert.throws(() => errorFeedLegSpecs('1/2', broken), /must be an object/);
});

test('a spec without recorded seconds counts as the median recorded spec, not its budget', t => {
  // c and the harness have no record: each weighs the median of 10, 100, 100.
  const durations = { 'flows/error-feed/a.spec.ts': 100, 'flows/error-feed/b.spec.ts': 100,
    'flows/error-feed/long.spec.ts': 10 };
  const dir = weighedSpecs(t, durations);
  assert.deepEqual(errorFeedSpecWeights(listEntitledErrorFeedSpecs(dir), dir), durations);
  assert.deepEqual([1, 2].map(index => errorFeedLegSpecs(`${index}/2`, dir)), [
    ['flows/error-feed/a.spec.ts', 'flows/error-feed/c.spec.ts', 'flows/error-feed/long.spec.ts'],
    ['flows/error-feed/b.spec.ts', 'harness/source.spec.ts']]);
});

test('the committed durations name only entitled specs on disk, in whole seconds', () => {
  const file = new URL('../.error-feed-durations.json', import.meta.url);
  const durations = JSON.parse(readFileSync(file, 'utf8'));
  assert.ok(durations && typeof durations === 'object' && !Array.isArray(durations));
  const all = listEntitledErrorFeedSpecs();
  const keys = Object.keys(durations);
  assert.deepEqual(keys, [...keys].sort(), 'keys are sorted');
  // A renamed or deleted spec must leave the file with it, so the file cannot go stale silently.
  for (const key of keys) assert.ok(all.includes(key), `${key} is not an entitled Error Feed spec on disk`);
  for (const [key, seconds] of Object.entries(durations)) assert.ok(Number.isInteger(seconds) && seconds >= 1, key);
  // The real legs are weighed by these seconds, not by budgets.
  const recordedSpecs = all.filter(spec => keys.includes(spec));
  assert.ok(recordedSpecs.length > 0);
  assert.deepEqual(errorFeedSpecWeights(all),
    Object.fromEntries(recordedSpecs.map(spec => [spec, durations[spec]])));
});

test('a leg checks its own slice, and every leg checks the whole manifest', () => {
  const manifest = { 'a.spec.ts': ['A'], 'b.spec.ts': ['B1', 'B2'] };
  assert.deepEqual(legManifest(manifest, ['b.spec.ts']), { 'b.spec.ts': ['B1', 'B2'] });
  // A leg spec the manifest does not name stays out, so the leg's file count fails.
  const unnamed = legManifest(manifest, ['b.spec.ts', 'new.spec.ts']);
  assert.equal(reconcile(unnamed, ['b.spec.ts', 'new.spec.ts'], report(pass), report(pass)).parity, false);
  assert.equal(wholeManifest(manifest, ['b.spec.ts', 'a.spec.ts']), true);
  assert.equal(wholeManifest(manifest, ['a.spec.ts']), false); // names a deleted spec
  assert.equal(wholeManifest(manifest, ['a.spec.ts', 'b.spec.ts', 'c.spec.ts']), false); // omits one
  assert.equal(wholeManifest({ 'a.spec.ts': ['A'], 'b.spec.ts': ['A'] }, ['a.spec.ts', 'b.spec.ts']), false);
  assert.equal(wholeManifest({ 'a.spec.ts': [] }, ['a.spec.ts']), false);
  assert.equal(wholeManifest({ 'a.spec.ts': 'A' }, ['a.spec.ts']), false);
  assert.equal(wholeManifest({}, []), false);
});

test('failed cases record only sanitized spec location and allowlisted matcher without free text', () => {
  const failed = {
    status: 'failed',
    retry: 0,
    duration: 42,
    attachments: ['private-attachment'],
    error: {
      location: {
        file: '/home/runner/work/future-agi/future-agi/e2e/flows/error-feed/membership-revisions.spec.ts',
        line: 51,
        column: 5,
      },
      message: 'Error: expect(received).toBe(expected)\nExpected: 8\nReceived: "private-actor-value"',
    },
  };
  const receipt = reconcile(manifest, ['one.spec.ts'], report(), report(failed));
  assert.equal(receipt.parity, false);
  assert.deepEqual(receipt.cases, [{
    id: 'CASE',
    listed: 1,
    status: 'failed',
    duration_ms: 42,
    failure: {
      file: 'flows/error-feed/membership-revisions.spec.ts',
      line: 51,
      column: 5,
      matcher: 'toBe',
    },
  }]);
  const serialized = JSON.stringify(receipt);
  assert.equal(serialized.includes('private-actor-value'), false);
  assert.equal(serialized.includes('private-attachment'), false);
  assert.equal(serialized.includes('/home/runner'), false);

  // Timed-out cases capture a closed timeout tag without copying message text.
  const timedOut = {
    status: 'timedOut',
    retry: 0,
    duration: 1440000,
    errors: [{ message: 'Test timeout of 1440000ms exceeded. actor=sensitive@example.com' }],
  };
  const timeoutReceipt = reconcile(manifest, ['one.spec.ts'], report(), report(timedOut));
  assert.deepEqual(timeoutReceipt.cases[0].failure, { matcher: 'testTimeout' });
  assert.equal(JSON.stringify(timeoutReceipt).includes('sensitive@example.com'), false);

  // Passing cases never emit failure metadata, and unsafe paths or unknown matchers are dropped.
  const passingWithError = { ...pass, error: failed.error };
  assert.deepEqual(reconcile(manifest, ['one.spec.ts'], report(), report(passingWithError)), {
    parity: true,
    cases: [{ id: 'CASE', listed: 1, status: 'passed', duration_ms: 17 }],
  });
  assert.equal(sanitizedFailure({
    error: {
      location: { file: '/etc/passwd', line: 0, column: -1 },
      message: 'expect(x).toLeakCustomValue("secret")',
    },
  }), null);
  assert.equal(sanitizedFailure({
    error: { location: { file: 'e2e/flows/error-feed/../../secret.ts' } },
  }), null);
});

test('checked-in e2e specs have no unrecognized E2E_STACK error-feed guards', () => {
  assert.deepEqual(findUnrecognizedErrorFeedStackGuards(), []);
});

test('unrecognized E2E_STACK error-feed guards and unregistered licensed specs fail the gate', t => {
  const dir = mkdtempSync(join(tmpdir(), 'error-feed-guard-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  for (const folder of ['flows/error-feed', 'flows/other', 'harness']) {
    mkdirSync(join(dir, folder), { recursive: true });
  }
  const ordinary = 'flows/error-feed/slack.spec.ts';
  writeFileSync(
    join(dir, ordinary),
    "test.skip(process.env.E2E_STACK === 'standalone', 'dist');\nconst meta = { area: 'error-feed' };\n",
  );
  const aliased = 'flows/error-feed/aliased-guard.spec.ts';
  writeFileSync(
    join(dir, aliased),
    "const stack = process.env.E2E_STACK;\ntest.skip(stack !== 'error-feed', 'licensed only');\n",
  );
  assert.deepEqual(findUnrecognizedErrorFeedStackGuards(dir), [aliased]);
  assert.throws(() => listEntitledErrorFeedSpecs(dir), /unrecognized E2E_STACK error-feed guard/);

  unlinkSync(join(dir, aliased));
  assert.deepEqual(findUnrecognizedErrorFeedStackGuards(dir), []);

  const unregistered = 'flows/other/unregistered-licensed.spec.ts';
  writeFileSync(join(dir, unregistered), "import { test } from '../../lib/error-feed-fixtures';\n");
  assert.deepEqual(listEntitledErrorFeedSpecs(dir), [unregistered]);
  assert.equal(wholeManifest({}, listEntitledErrorFeedSpecs(dir)), false);
});
