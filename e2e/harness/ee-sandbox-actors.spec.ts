import { test, expect } from '@playwright/test';
import { createdBodyFromCaps, createSandboxAsOwner, foreignAttempts, runForeignAttempts, allRefused, evidenceOf,
  SANDBOX_ROOT, type SandboxSend, type ForeignActor } from '../lib/ee-sandbox-actors';

const A = { name: 'A' }, B = { name: 'B' }, B2 = { name: 'B2' };
const caps = { defaultTemplate: 'tpl-default', defaultSize: 'small', defaultNetwork: 'none', idleTtlSeconds: { default: 600 } };

test('createdBodyFromCaps follows the console form: catalog template when offered, else image; network none', () => {
  expect(createdBodyFromCaps(caps, 'box')).toEqual({ name: 'box', template: 'tpl-default', size: 'small', network: 'none', idleTtlSeconds: 600 });
  expect(createdBodyFromCaps({ defaultImage: 'img:1', idleTtlSeconds: { default: 60 } }, 'box'))
    .toEqual({ name: 'box', image: 'img:1', network: 'none', idleTtlSeconds: 60 });
});

test('createSandboxAsOwner creates, waits for active, writes a random marker and records only its hash', async () => {
  const calls: Array<{ actor: unknown; method: string; path: string; data?: unknown }> = [];
  let polls = 0;
  const send: SandboxSend = async (actor, method, path, data) => {
    calls.push({ actor, method, path, data });
    if (method === 'GET' && path === SANDBOX_ROOT) return { status: 200, body: { sandboxes: [], caps } };
    if (method === 'POST' && path === SANDBOX_ROOT) return { status: 201, body: { sandbox: { id: 'sbx-1', status: 'starting' } } };
    if (method === 'GET' && path === `${SANDBOX_ROOT}/sbx-1`) return { status: 200, body: { sandbox: { id: 'sbx-1', status: ++polls < 3 ? 'starting' : 'active' } } };
    if (method === 'PUT') return { status: 200, body: { file: { path: 'marker.txt', bytes: 8 } } };
    return { status: 500, body: {} };
  };
  const made = await createSandboxAsOwner(send, A, { name: 'box', markerName: 'marker.txt', markerValue: 'secret-value-123', sleep: async () => {} });
  expect(made.sandboxId).toBe('sbx-1');
  expect(made.markerPath).toBe('marker.txt');
  expect(made.markerSha256).toMatch(/^sha256:[a-f0-9]{64}$/);
  expect(JSON.stringify(made)).not.toContain('secret-value-123');
  const put = calls.find(call => call.method === 'PUT')!;
  expect(put.path).toBe(`${SANDBOX_ROOT}/sbx-1/files/marker.txt`);
  expect(put.data).toEqual({ content: 'secret-value-123', encoding: 'utf8' });
  expect(calls.every(call => call.actor === A)).toBe(true);
});

test('createSandboxAsOwner fails when the sandbox never becomes active', async () => {
  const send: SandboxSend = async (_a, method, path) => {
    if (method === 'GET' && path === SANDBOX_ROOT) return { status: 200, body: { caps } };
    if (method === 'POST') return { status: 201, body: { sandbox: { id: 'sbx-1' } } };
    return { status: 200, body: { sandbox: { id: 'sbx-1', status: 'starting' } } };
  };
  await expect(createSandboxAsOwner(send, A, { name: 'n', markerName: 'm', markerValue: 'v', sleep: async () => {}, maxPolls: 3 }))
    .rejects.toThrow(/not active/);
});

test('foreignAttempts covers list, read, write and delete against the owner sandbox id', () => {
  const attempts = foreignAttempts('sbx-1', 'marker.txt');
  expect(attempts.map(a => a.verb)).toEqual(['list', 'read', 'write', 'delete']);
  expect(attempts.map(a => `${a.method} ${a.path}`)).toEqual([
    `GET ${SANDBOX_ROOT}`, `GET ${SANDBOX_ROOT}/sbx-1`, `PUT ${SANDBOX_ROOT}/sbx-1/files/marker.txt`, `DELETE ${SANDBOX_ROOT}/sbx-1`]);
  expect((attempts[2].data as { content: string }).content).not.toBe('');
});

const actors: ForeignActor<{ name: string }>[] = [{ label: 'ownerB', actor: B }, { label: 'memberB', actor: B2 }];
const refuse = (status: number): SandboxSend => async (_a, method, path) =>
  method === 'GET' && path === SANDBOX_ROOT ? { status: 200, body: { sandboxes: [{ id: 'sbx-b' }] } } : { status, body: {} };

test('runForeignAttempts records {actor, verb, status} per attempt and calls afterEach after every one', async () => {
  const seen: string[] = [];
  const rows = await runForeignAttempts(refuse(404), actors, foreignAttempts('sbx-1', 'm.txt'),
    async row => { seen.push(`${row.actor}:${row.verb}`); });
  expect(rows).toHaveLength(8);
  expect(rows[0]).toMatchObject({ actor: 'ownerB', verb: 'list', status: 200, leaked: false, refused: true });
  expect(rows.slice(1, 4).every(row => row.status === 404 && row.refused)).toBe(true);
  expect(seen).toHaveLength(8);
  expect(allRefused(rows)).toBe(true);
});

test('a 200 on read, write or delete fails; so does a list that shows the owner sandbox', async () => {
  for (const verb of ['read', 'write', 'delete'] as const) {
    const send: SandboxSend = async (_a, method, path) => {
      if (method === 'GET' && path === SANDBOX_ROOT) return { status: 200, body: { sandboxes: [] } };
      const attempt = foreignAttempts('sbx-1', 'm.txt').find(a => a.method === method && a.path === path)!;
      return { status: attempt.verb === verb ? 200 : 404, body: {} };
    };
    const rows = await runForeignAttempts(send, actors, foreignAttempts('sbx-1', 'm.txt'));
    expect(allRefused(rows), verb).toBe(false);
  }
  const leaking: SandboxSend = async (_a, method, path) =>
    method === 'GET' && path === SANDBOX_ROOT ? { status: 200, body: { sandboxes: [{ id: 'sbx-1' }] } } : { status: 404, body: {} };
  const rows = await runForeignAttempts(leaking, actors, foreignAttempts('sbx-1', 'm.txt'));
  expect(rows[0]).toMatchObject({ verb: 'list', leaked: true, refused: false });
  expect(allRefused(rows)).toBe(false);
});

test('afterEach runs even when an attempt throws, and the error is not swallowed', async () => {
  let after = 0;
  const send: SandboxSend = async () => { throw new Error('transport'); };
  await expect(runForeignAttempts(send, actors, foreignAttempts('sbx-1', 'm.txt'), async () => { after++; })).rejects.toThrow('transport');
  expect(after).toBe(1);
});

test('evidenceOf carries counts, statuses and hashes, never ids or values', async () => {
  const rows = await runForeignAttempts(refuse(403), actors, foreignAttempts('sbx-1', 'm.txt'));
  const evidence = JSON.stringify(evidenceOf('sbx-1', rows));
  expect(evidence).not.toContain('sbx-1');
  expect(evidence).toMatch(/sha256:[a-f0-9]{64}/);
  expect(JSON.parse(evidence).table).toHaveLength(8);
});
