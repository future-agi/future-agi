import { test, expect } from '@playwright/test';
import {
  fingerprint, playgroundForeignKbBody, classifyPlaygroundRefusal, readKbState,
  boundedRefusalObservation, DISPATCH_RECORD_GAP, type KbSend,
} from '../lib/playground-kb';

const KB = '11111111-1111-4111-8111-111111111111';
const FILE = '22222222-2222-4222-8222-222222222222';
const TPL = '33333333-3333-4333-8333-333333333333';
const actor = { tokens: { access: 'x' }, organizationId: 'o', workspaceId: 'w' } as never;

function fakeSend(over: { listRows?: unknown[]; filesRows?: unknown[]; status?: string; updated?: string } = {}): KbSend {
  return async (_a, method, path) => {
    if (path === '/model-hub/knowledge-base/list/' && method === 'GET')
      return { status: 200, body: { result: { table_data: over.listRows ?? [{ id: KB, name: 'kb' }] } } };
    if (path === '/model-hub/knowledge-base/files/' && method === 'POST')
      return { status: 200, body: { result: {
        table_data: over.filesRows ?? [{ id: FILE, name: 'f.txt', file_size: 12, status: over.status ?? 'Completed', updated: over.updated ?? 't1', updated_by: 'u' }],
        matching_file_ids: [FILE], status: over.status ?? 'Completed', status_count: 0, total_rows: 1, last_updated: over.updated ?? 't1' } } };
    return { status: 404, body: {} };
  };
}

test('fingerprint is sha256-prefixed, key-order independent, hides raw value', () => {
  const a = fingerprint({ a: 1, b: [2, 3] });
  expect(a).toMatch(/^sha256:[0-9a-f]{64}$/);
  expect(fingerprint({ b: [2, 3], a: 1 })).toBe(a);
  expect(a).not.toContain(KB);
});

test('foreign-KB playground body cites kb and template only, no model-bearing payload', () => {
  const body = playgroundForeignKbBody(TPL, KB);
  expect(body).toMatchObject({ template_id: TPL, kb_id: KB });
  expect(Object.keys(body).sort()).toEqual(['config', 'error_localizer', 'kb_id', 'mapping', 'template_id']);
});

test('refusal classification: only 404 Knowledge base not found proves the KB-scope refusal', () => {
  expect(classifyPlaygroundRefusal(404, { status: false, result: 'Knowledge base not found' })).toBe('kb-scope-refused');
  expect(classifyPlaygroundRefusal(402, { result: 'upgrade' })).toBe('inconclusive-gated-before-kb-check');
  expect(classifyPlaygroundRefusal(400, { result: 'Missing eval template' })).toBe('inconclusive-gated-before-kb-check');
  expect(classifyPlaygroundRefusal(404, { result: 'something else' })).toBe('inconclusive-gated-before-kb-check');
  expect(classifyPlaygroundRefusal(200, { result: {} })).toBe('accepted-or-dispatched');
  expect(classifyPlaygroundRefusal(500, {})).toBe('server-error');
});

test('KB state fingerprint is stable and ignores volatile indexing status/timestamps', async () => {
  const s1 = await readKbState(fakeSend(), actor, KB);
  const s2 = await readKbState(fakeSend({ status: 'Processing', updated: 't2' }), actor, KB);
  expect(s1.fingerprint).toBe(s2.fingerprint);
  expect(s1.fileCount).toBe(1);
  expect(s1.listedKbIds).toContain(KB);
});

test('KB state fingerprint changes when a file disappears or KB vanishes from list', async () => {
  const base = await readKbState(fakeSend(), actor, KB);
  const noFile = await readKbState(fakeSend({ filesRows: [] }), actor, KB);
  const noKb = await readKbState(fakeSend({ listRows: [] }), actor, KB);
  expect(noFile.fingerprint).not.toBe(base.fingerprint);
  expect(noKb.fingerprint).not.toBe(base.fingerprint);
});

test('KB state read fails loudly on non-200 rather than fingerprinting an error', async () => {
  await expect(readKbState(async () => ({ status: 500, body: {} }), actor, KB)).rejects.toThrow(/status 500/);
});

test('bounded refusal observation measures status, size, time and flags breaches', async () => {
  const ok = await boundedRefusalObservation(async () => ({ status: 404, body: { result: 'Knowledge base not found' } }),
    { maxBytes: 4096, maxMs: 5000 });
  expect(ok.classification).toBe('kb-scope-refused');
  expect(ok.withinBounds).toBe(true);
  expect(ok.bodyBytes).toBeGreaterThan(0);
  const big = await boundedRefusalObservation(async () => ({ status: 404, body: { result: 'Knowledge base not found' + 'x'.repeat(9000) } }),
    { maxBytes: 4096, maxMs: 5000 });
  expect(big.withinBounds).toBe(false);
  const slow = await boundedRefusalObservation(async () => { await new Promise(r => setTimeout(r, 30)); return { status: 404, body: {} }; },
    { maxBytes: 4096, maxMs: 5 });
  expect(slow.withinBounds).toBe(false);
});

test('observation never carries raw body text or ids', async () => {
  const o = await boundedRefusalObservation(async () => ({ status: 404, body: { result: `Knowledge base not found ${KB}` } }),
    { maxBytes: 4096, maxMs: 5000 });
  expect(JSON.stringify(o)).not.toContain(KB);
  expect(o.bodyFingerprint).toMatch(/^sha256:/);
});

test('dispatch record gap is stated precisely', () => {
  expect(DISPATCH_RECORD_GAP).toMatch(/get-eval-logs/);
  expect(DISPATCH_RECORD_GAP).toMatch(/log_id/);
});
