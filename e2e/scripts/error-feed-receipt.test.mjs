import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { listEntitledErrorFeedSpecs } from '../lib/shard.ts';
import { reconcile } from './error-feed-receipt.mjs';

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
