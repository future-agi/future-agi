import { test, expect } from '@playwright/test';
import {
  PHASES, TRANSITION_SERVICES, buildReceipt, planTransition, requireDisposableStack, runTransition, validateReceiptChain,
} from '../scripts/journey-transition.mjs';
import { compareReplay, parseRetained, retainedDigest, serializeRetained, type RetainedFixture } from '../lib/journey-retained';

// J03.L8 (HR-JRN-15), offline: the transition controls the rig recipe invokes, the per-phase receipts, and the
// retained-fixture replay comparison. No stack is touched; nothing here restarts anything.

const DISPOSABLE = { E2E_JOURNEY_TRANSITIONS: '1', E2E_COMPOSE_PROJECT: 'futureagi-e2e-jrn-r1' };
const D1 = `sha256:${'1'.repeat(64)}`;
const D2 = `sha256:${'2'.repeat(64)}`;

test('controls: refuse any stack that is not an opted-in disposable journey project', () => {
  expect(() => requireDisposableStack(DISPOSABLE)).not.toThrow();
  expect(() => requireDisposableStack({})).toThrow(/disposable/);
  expect(() => requireDisposableStack({ ...DISPOSABLE, E2E_JOURNEY_TRANSITIONS: '0' })).toThrow(/disposable/);
  // The shared default project and look-alikes are never restartable.
  for (const project of ['futureagi-e2e', 'futureagi-e2e-jrn-', 'futureagi-e2e-jrn-R1', 'prod-futureagi-e2e-jrn-r1', undefined]) {
    expect(() => requireDisposableStack({ ...DISPOSABLE, E2E_COMPOSE_PROJECT: project }), String(project)).toThrow(/disposable/);
  }
  expect(() => requireDisposableStack({ ...DISPOSABLE, DOCKER_HOST: 'tcp://10.0.0.5:2375' })).toThrow(/disposable/);
  expect(() => requireDisposableStack({ ...DISPOSABLE, DOCKER_CONTEXT: 'remote' })).toThrow(/disposable/);
});

test('controls: three phases in order; baseline acts on nothing, restart restarts, replace recreates', () => {
  expect(PHASES).toEqual(['baseline', 'restart', 'replace']);
  expect(planTransition('baseline')).toEqual({ phase: 'baseline', services: [], argv: null });
  const restart = planTransition('restart');
  expect(restart.argv).toEqual(['compose', 'restart', ...TRANSITION_SERVICES.restart]);
  const replace = planTransition('replace');
  expect(replace.argv).toEqual(['compose', 'up', '-d', '--force-recreate', '--no-deps', ...TRANSITION_SERVICES.replace]);
  // Data stores keep their state across both transitions: the fixtures must survive them.
  for (const store of ['postgres', 'clickhouse', 'redis', 'minio']) {
    expect(TRANSITION_SERVICES.restart).not.toContain(store);
    expect(TRANSITION_SERVICES.replace).not.toContain(store);
  }
  expect(TRANSITION_SERVICES.restart).toEqual(expect.arrayContaining(['backend', 'worker', 'agentcc-gateway']));
  expect(() => planTransition('teardown')).toThrow(/phase/);
});

// Each phase starts after the previous one ends: baseline 10:00, restart 10:10, replace 10:20.
const AT: Record<string, string> = { baseline: '10:00', restart: '10:10', replace: '10:20' };
const receipt = (phase: string, over: Record<string, unknown> = {}) => buildReceipt({
  phase, project: 'futureagi-e2e-jrn-r1', startedAt: `2026-11-21T${AT[phase]}:00.000Z`, finishedAt: `2026-11-21T${AT[phase]}:30.000Z`,
  sourceDigest: D1, contractDigest: D2,
  before: { backend: 'cid-b1', worker: 'cid-w1' },
  after: { backend: phase === 'replace' ? 'cid-b2' : 'cid-b1', worker: phase === 'replace' ? 'cid-w2' : 'cid-w1' },
  ...over,
});

test('receipt: names each service by a hash of its container id, never the id, and says whether it was recreated', () => {
  const r = receipt('replace');
  expect(r.schema).toBe('journey-phase-receipt/v1');
  expect(r.services.map((s: { service: string }) => s.service)).toEqual(['backend', 'worker']);
  expect(r.services.every((s: { recreated: boolean }) => s.recreated)).toBe(true);
  expect(JSON.stringify(r)).not.toMatch(/cid-/);
  expect(receipt('restart').services.every((s: { recreated: boolean }) => !s.recreated)).toBe(true);
  expect(() => receipt('restart', { sourceDigest: 'abc' })).toThrow(/digest/);
  expect(() => receipt('restart', { finishedAt: 'yesterday' })).toThrow(/time/);
});

test('receipt chain: baseline, restart and replace bound to one project and one source/contract digest', () => {
  const chain = [receipt('baseline', { before: {}, after: {} }), receipt('restart'), receipt('replace')];
  expect(validateReceiptChain(chain)).toEqual({ ok: true, problems: [] });
});

test('receipt chain: a missing, reordered or foreign phase is named', () => {
  const base = receipt('baseline', { before: {}, after: {} });
  expect(validateReceiptChain([base, receipt('restart')]).problems).toContain('missing phase replace');
  expect(validateReceiptChain([receipt('restart'), base, receipt('replace')]).problems).toContain('phases out of order');
  expect(validateReceiptChain([base, receipt('restart', { sourceDigest: D2 }), receipt('replace')]).problems)
    .toContain('restart: source digest differs from baseline');
  expect(validateReceiptChain([base, receipt('restart', { contractDigest: D1 }), receipt('replace')]).problems)
    .toContain('restart: contract digest differs from baseline');
  expect(validateReceiptChain([base, receipt('restart', { project: 'futureagi-e2e-jrn-other' }), receipt('replace')]).problems)
    .toContain('restart: project differs from baseline');
});

test('receipt chain: a restart that recreated containers, or a replace that did not, is not what it claims', () => {
  const base = receipt('baseline', { before: {}, after: {} });
  const recreatedRestart = receipt('restart', { after: { backend: 'cid-b9', worker: 'cid-w1' } });
  expect(validateReceiptChain([base, recreatedRestart, receipt('replace')]).problems)
    .toContain('restart: backend was recreated');
  const keptReplace = receipt('replace', { after: { backend: 'cid-b1', worker: 'cid-w2' } });
  expect(validateReceiptChain([base, receipt('restart'), keptReplace]).problems).toContain('replace: backend was not recreated');
  const early = receipt('restart', { startedAt: '2026-11-21T09:00:00.000Z', finishedAt: '2026-11-21T09:00:10.000Z' });
  expect(validateReceiptChain([base, early, receipt('replace')]).problems).toContain('restart: starts before the previous phase ends');
});

const FIXTURE: RetainedFixture = {
  schema: 'journey-retained/v1', sourceDigest: D1, contractDigest: D2,
  actors: [
    { label: 'ownerA', email: 'a@example.test', password: 'synthetic-pass-A1', /* gitleaks:allow */ organizationId: 'org-a', workspaceId: 'ws-a' },
    { label: 'ownerB', email: 'b@example.test', password: 'synthetic-pass-B1', /* gitleaks:allow */ organizationId: 'org-b', workspaceId: 'ws-b' },
  ],
  seeds: { dataset: 'ds-1', cell: 'cell-1', mcpServer: 'srv-a', virtualServer: 'vs-a' },
};

test('retained fixture: round-trips, and its digest names the identities but never the passwords', () => {
  const raw = serializeRetained(FIXTURE);
  expect(parseRetained(raw)).toEqual(FIXTURE);
  const digest = retainedDigest(FIXTURE);
  expect(digest).toMatch(/^sha256:[0-9a-f]{64}$/);
  expect(digest).toBe(retainedDigest({ ...FIXTURE, actors: FIXTURE.actors.map(a => ({ ...a, password: 'other-secret-value' })) }));
  expect(digest).not.toBe(retainedDigest({ ...FIXTURE, seeds: { ...FIXTURE.seeds, dataset: 'ds-2' } }));
});

test('retained fixture: a malformed file fails without echoing its values', () => {
  for (const raw of ['', '{', JSON.stringify({ ...FIXTURE, schema: 'x' }), JSON.stringify({ ...FIXTURE, actors: [] }),
    JSON.stringify({ ...FIXTURE, actors: [{ ...FIXTURE.actors[0], password: '' }] }),
    JSON.stringify({ ...FIXTURE, sourceDigest: 'synthetic-pass-A1' })]) {
    let message = '';
    try { parseRetained(raw); } catch (e) { message = (e as Error).message; }
    expect(message).toMatch(/retained fixture/i);
    expect(message).not.toContain('synthetic-pass-A1');
  }
});

const leg = (name: string, status: number, unchanged = true) => ({ leg: name, attempts: [{ name: 'foreign write', status, unchanged }] });

test('replay comparison: identical complete results across phases pass', () => {
  const base = [leg('L1', 404), leg('L6', 404)];
  expect(compareReplay(base, [leg('L1', 404), leg('L6', 404)], ['L1', 'L6'])).toEqual({ identical: true, problems: [] });
});

test('replay comparison: a changed status, a changed A state or a missing leg is named', () => {
  const base = [leg('L1', 404), leg('L6', 404)];
  expect(compareReplay(base, [leg('L1', 200), leg('L6', 404)], ['L1', 'L6']).problems).toContain('L1: results differ from baseline');
  expect(compareReplay(base, [leg('L1', 404, false), leg('L6', 404)], ['L1', 'L6']).problems).toContain('L1: A changed after a B attempt');
  expect(compareReplay(base, [leg('L1', 404)], ['L1', 'L6']).problems).toContain('L6: missing from replay');
  expect(compareReplay([leg('L1', 404)], [leg('L1', 404), leg('L6', 404)], ['L1', 'L6']).problems).toContain('L6: missing from baseline');
});

test('runTransition: reads container ids around the action, runs only the planned argv, writes one value-free receipt', () => {
  const calls: string[][] = [];
  let generation = 1;
  const run = (argv: string[]) => {
    calls.push(argv);
    if (argv[1] === 'ps') return `cid-${argv[3]}-${generation}\n`;
    if (argv[1] === 'up') generation = 2;
    return '';
  };
  const written: Record<string, string> = {};
  const env = { ...DISPOSABLE, E2E_SOURCE_DIGEST: D1, E2E_CONTRACT_DIGEST: D2 };
  const times = ['2026-11-21T10:20:00.000Z', '2026-11-21T10:20:40.000Z'];
  const r = runTransition('replace', env, { run, now: () => times.shift() as string, write: (name, text) => { written[name] = text; } });
  expect(calls.filter(c => c[1] !== 'ps')).toEqual([planTransition('replace').argv]);
  expect(r.services.every((s: { recreated: boolean }) => s.recreated)).toBe(true);
  expect(Object.keys(written)).toEqual(['replace.json']);
  expect(written['replace.json']).not.toMatch(/cid-/);
  expect(() => runTransition('replace', { ...env, E2E_COMPOSE_PROJECT: 'futureagi-e2e' }, { run, write: () => {} })).toThrow(/disposable/);
  expect(calls.filter(c => c[1] === 'restart' || c[1] === 'up')).toHaveLength(1);
});
