import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { redactionSafeSuffix } from '../lib/redaction-safe-suffix.ts';

const SIMULATE_FLOWS = fileURLToPath(new URL('../flows/simulate/', import.meta.url));
// Exact timestamps that tripped Presidio in base-36 (mx96y18z -> PERSON) and hex (0-19987654321 -> PHONE_NUMBER).
const FAILING_BASE36_MS = Number.parseInt('mx96y18z', 36);
const FAILING_HEX_MS = 0x19987654321;

test('redactionSafeSuffix formats previously failing instants with no letters or multi-digit runs', () => {
  assert.equal(FAILING_BASE36_MS.toString(36), 'mx96y18z');
  assert.equal(FAILING_HEX_MS.toString(16), '19987654321');

  const fromBase36 = redactionSafeSuffix(0, FAILING_BASE36_MS);
  const fromHex = redactionSafeSuffix(0, FAILING_HEX_MS);
  const multiDigitWorker = redactionSafeSuffix(12, FAILING_BASE36_MS);

  assert.equal(fromBase36, '0-1_7_9_6_4_0_1_2_8_8_4_0_3');
  assert.equal(fromHex, '0-1_7_5_8_9_1_3_1_8_4_5_4_5');
  assert.equal(multiDigitWorker, '1_2-1_7_9_6_4_0_1_2_8_8_4_0_3');
  assert.equal(redactionSafeSuffix(0, 0), '0-0');

  for (const suffix of [fromBase36, fromHex, multiDigitWorker]) {
    assert.doesNotMatch(suffix, /[A-Za-z]/);
    assert.doesNotMatch(suffix, /\d{2}/);
    assert.match(suffix, /^\d(?:_\d)*-\d(?:_\d)*$/);
  }
});

test('redactionSafeSuffix stays injective and rejects invalid inputs', () => {
  const seen = new Set();
  for (const worker of [0, 1, 9, 10, 12, 21]) {
    for (const ms of [0, 1, 12, 123, FAILING_HEX_MS, FAILING_BASE36_MS, FAILING_BASE36_MS + 1]) {
      const suffix = redactionSafeSuffix(worker, ms);
      assert.equal(seen.has(suffix), false, `duplicate suffix ${suffix} for (${worker}, ${ms})`);
      seen.add(suffix);
      assert.doesNotMatch(suffix, /[A-Za-z]/);
      assert.doesNotMatch(suffix, /\d{2}/);
    }
  }

  for (const bad of [-1, 1.5, Number.NaN, Number.POSITIVE_INFINITY]) {
    assert.throws(() => redactionSafeSuffix(bad, FAILING_BASE36_MS), RangeError);
    assert.throws(() => redactionSafeSuffix(0, bad), RangeError);
  }
});

test('every evidence-import spec uses redactionSafeSuffix instead of base-36 or hex timestamps', () => {
  const specs = readdirSync(SIMULATE_FLOWS)
    .filter((name) => name.startsWith('evidence-import-') && name.endsWith('.spec.ts'))
    .sort();
  assert.ok(specs.includes('evidence-import-observe-in-drawer.spec.ts'));
  assert.ok(specs.includes('evidence-import-from-dataset.spec.ts'));

  for (const name of specs) {
    const source = readFileSync(join(SIMULATE_FLOWS, name), 'utf8');
    assert.match(source, /\bredactionSafeSuffix\s*\(/, `${name} must use redactionSafeSuffix`);
    assert.doesNotMatch(source, /Date\.now\(\)\.toString\((?:16|36)\)/, `${name} must not use base-16 or base-36 timestamps`);
  }
});
