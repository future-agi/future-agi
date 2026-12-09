// The per-cell inventory receipt is written into the Playwright output directory, which the
// trace-hygiene teardown audits byte by byte and refuses on any finding. Its tenant digests are
// sha256 values, so they must be written in the audited "sha256:<hex>" form (exempt as a
// content digest) and still reconcile as independent 64-hex tenant sets.
import { mkdtempSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test, expect } from '@playwright/test';
import { auditBuffer } from '../scripts/evidence-audit/audit.mjs';
import { recordLandingInventory, reconcileLandingInventory } from '../flows/auth/workspace-landing.inventory';

const scopes = (a: string, b: string) => ({ ownerA: { organizationId: a }, ownerB: { organizationId: b } }) as never;
const write = (cell: string, a: string, b: string) => {
  const dir = mkdtempSync(path.join(tmpdir(), 'inventory-audit-'));
  const info = { title: `AUTH-E2E-018: ${cell}`, retry: 0, repeatEachIndex: 0, project: { name: 'chromium' },
    outputPath: (name: string) => path.join(dir, name) } as never;
  recordLandingInventory(info, 'chromium', cell as never, scopes(a, b), []);
  return path.join(dir, `landing-inventory-${cell}.json`);
};

test('inventory receipt passes the evidence audit that the output directory gets', () => {
  const file = write('invite-cancelled', 'org-owner-a-synthetic-1', 'org-owner-b-synthetic-2');
  const report = auditBuffer(readFileSync(file), 'landing-inventory-invite-cancelled.json');
  expect(report.hits).toEqual([]);
  expect(report.refused).toBe(false);
});

test('inventory tenant digests keep the reconcile contract: two distinct 64-hex values', () => {
  const record = JSON.parse(readFileSync(write('invite-link', 'org-a-1', 'org-b-1'), 'utf8'));
  expect(record.tenantDigests).toHaveLength(2);
  for (const d of record.tenantDigests) expect(d).toMatch(/^sha256:[a-f0-9]{64}$/);
  expect(new Set(record.tenantDigests).size).toBe(2);
  expect(typeof reconcileLandingInventory).toBe('function');
});
