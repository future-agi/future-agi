import { test, expect, type APIRequestContext } from '@playwright/test';
import * as demoSeed from '../lib/demo-seed';
import type { ComposeResult, ComposeRunner } from '../lib/demo-seed';
import { provisionActor } from '../lib/provisioning';

// Offline contract for OME-1159: provisionActor only starts the demo seed; a spec that needs the
// demo data waits for it with waitForDemoSeed. The compose exec is stubbed, no stack is reached.
const ORG = '3c2b1a09-8f7e-4d6c-9b5a-4e3d2c1b0a99';
const STANDALONE = { E2E_STACK: 'standalone' } as const;
const LOCAL = 'http://localhost:8100';
const line = (status: string, org = ORG) =>
  JSON.stringify({ org_id: org, request_id: '7a6b5c4d-3e2f-4a1b-8c9d-0e1f2a3b4c5d', status });
const SLOW_SEED_MS = 5_000;
const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms));

function stubRequest(calls: string[]) {
  return {
    post: async (url: string) => {
      const path = new URL(url).pathname;
      calls.push(path);
      const body = path === '/accounts/token/' ? { access: 'async-fixture-access', refresh: 'async-fixture-refresh' }
        : path === '/accounts/key/generate_secret_key/'
          ? { status: true, result: { api_key: 'async-fixture-public', secret_key: 'async-fixture-secret' } } : {};
      return { status: () => 200, text: async () => JSON.stringify(body) };
    },
    get: async (url: string) => {
      calls.push(new URL(url).pathname);
      return { status: () => 200, text: async () => JSON.stringify({ organization: { id: ORG }, default_workspace_id: 'async-workspace' }) };
    },
  } as unknown as APIRequestContext;
}

/** process.env as a Standalone run with the seed on, restored afterwards. */
async function onStandalone(body: () => Promise<void>) {
  const keys = ['E2E_STACK', 'E2E_DEMO_SEED', 'E2E_VALUE_FREE', 'NO_STARTUP_DB_MUTATIONS'] as const;
  const saved = keys.map((key) => [key, process.env[key]] as const);
  process.env.E2E_STACK = 'standalone';
  delete process.env.E2E_DEMO_SEED; delete process.env.E2E_VALUE_FREE; delete process.env.NO_STARTUP_DB_MUTATIONS;
  try {
    test.skip(demoSeed.demoSeedSkip(process.env) !== null, 'E2E_API_URL is not the local stack');
    await body();
  } finally {
    for (const [key, value] of saved) if (value === undefined) delete process.env[key]; else process.env[key] = value;
  }
}

/**
 * A runner that acts like seed_demo_workspace for a seed taking `ms`: without --wait it
 * answers at once (queued, then in_flight); with --wait N it holds up to N seconds for the
 * seed, then reports completed or in_flight.
 */
function slowSeed(ms: number, org = ORG) {
  const calls: string[][] = [];
  let started = 0;
  let finished = false;
  const run: ComposeRunner = async (args) => {
    calls.push([...args]);
    const first = !started;
    if (first) started = Date.now();
    const i = args.indexOf('--wait');
    const waitMs = i < 0 ? 0 : Number(args[i + 1]) * 1000;
    const left = started + ms - Date.now();
    if (waitMs > 0 && left > 0) await sleep(Math.min(left, waitMs));
    if (Date.now() >= started + ms) { finished = true; return { code: 0, stdout: `${line('completed', org)}\n`, stderr: '' }; }
    const status = first ? 'queued' : 'in_flight';
    return { code: waitMs > 0 ? 1 : 0, stdout: `${line(status, org)}\n`, stderr: '' };
  };
  return { calls, run, done: () => finished };
}

test('offline: provisionActor returns before a slow demo seed completes', async () => {
  await onStandalone(async () => {
    const calls: string[] = [];
    const seed = slowSeed(SLOW_SEED_MS);
    const t0 = Date.now();
    const actor = await provisionActor(stubRequest(calls), 'async', { seedRunner: seed.run });
    const elapsed = Date.now() - t0;
    // The seed was started (one exec, after every credential) but provisioning did not wait for it.
    expect(seed.calls).toHaveLength(1);
    expect(calls.at(-1)).toBe('/accounts/key/generate_secret_key/');
    expect(seed.done()).toBe(false);
    expect(elapsed).toBeLessThan(SLOW_SEED_MS / 2);
    expect(actor.demoSeed).not.toBe('completed');
  });
});

test('offline: startDemoSeed execs seed_demo_workspace without --wait and returns at once; a failed exec is recorded, not thrown', async () => {
  const pending: ComposeResult[] = [];
  const calls: string[][] = [];
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const run: ComposeRunner = async (args) => { calls.push([...args]); await gate; return pending.shift() ?? { code: 1, stdout: '', stderr: 'boom' }; };
  const org = '5e4d3c2b-1a09-4f8e-8d7c-6b5a4f3e2d1c';
  expect(demoSeed.startDemoSeed(org, { env: STANDALONE, run, apiUrl: LOCAL })).toBe('started');
  expect(calls).toEqual([['compose', 'exec', '-T', 'app', 'env', 'NO_STARTUP_DB_MUTATIONS=false', 'python', 'manage.py',
    'seed_demo_workspace', '--org', org, '--json']]);
  // A second start for the same org does not exec again.
  expect(demoSeed.startDemoSeed(org, { env: STANDALONE, run, apiUrl: LOCAL })).toBe('started');
  expect(calls).toHaveLength(1);
  // Opt-out and non-Standalone targets never exec.
  expect(demoSeed.startDemoSeed(ORG, { env: { ...STANDALONE, E2E_DEMO_SEED: '0' }, run, apiUrl: LOCAL })).toBe('skipped');
  expect(demoSeed.startDemoSeed(ORG, { env: {}, run, apiUrl: LOCAL })).toBe('skipped');
  expect(calls).toHaveLength(1);
  // The exec fails (exit 1, no status line): no unhandled rejection; waitForDemoSeed names it.
  release();
  await sleep(10);
  await expect(demoSeed.waitForDemoSeed(org, { env: STANDALONE, run, apiUrl: LOCAL, timeoutMs: 1_000, pollMs: 10 }))
    .rejects.toThrow(`demo seed for organization ${org} printed no status (exit 1)`);
});

test('offline: waitForDemoSeed resolves once the seed reports completed', async () => {
  const org = '8b7a6f5e-4d3c-4b2a-9f0e-1d2c3b4a5f6e';
  const seed = slowSeed(600, org);
  const deps = { env: STANDALONE, run: seed.run, apiUrl: LOCAL };
  expect(demoSeed.startDemoSeed(org, deps)).toBe('started');
  expect(seed.done()).toBe(false);
  expect(await demoSeed.waitForDemoSeed(org, { ...deps, timeoutMs: 10_000, pollMs: 50 })).toBe('completed');
  expect(seed.done()).toBe(true);
  // The start (no --wait) answered queued; then the same command, bounded with --wait 1..15, read completed.
  expect(seed.calls.length).toBeGreaterThanOrEqual(2);
  expect(seed.calls[0]).not.toContain('--wait');
  for (const args of seed.calls.slice(1)) {
    expect(args).toEqual(demoSeed.demoSeedArgs(org, {}, Number(args[args.indexOf('--wait') + 1])));
    const wait = Number(args[args.indexOf('--wait') + 1]);
    expect(wait).toBeGreaterThanOrEqual(1);
    expect(wait).toBeLessThanOrEqual(10);
  }
  // Opt-out: nothing to wait for.
  expect(await demoSeed.waitForDemoSeed(org, { env: { ...STANDALONE, E2E_DEMO_SEED: '0' }, run: seed.run, apiUrl: LOCAL }))
    .toBe('skipped');
});

test('offline: waitForDemoSeed rejects on timeout naming the org and the last status', async () => {
  const org = '6f5e4d3c-2b1a-4098-9f8e-7d6c5b4a3f2e';
  const calls: string[][] = [];
  const run: ComposeRunner = async (args) => { calls.push([...args]); return { code: 1, stdout: line('in_flight', org), stderr: '' }; };
  const error = await demoSeed.waitForDemoSeed(org, { env: STANDALONE, run, apiUrl: LOCAL, timeoutMs: 300, pollMs: 50 })
    .then(() => null, (e: Error) => e);
  expect(error?.message).toContain(`demo seed for organization ${org} did not complete within 300 ms (last status: in_flight)`);
  expect(error?.message).toContain(`seed_demo_workspace --org ${org}`);
  expect(calls.length).toBeGreaterThanOrEqual(2);
  // Value-free runs never name the org id.
  const vf = await demoSeed.waitForDemoSeed(org, { env: { ...STANDALONE, E2E_VALUE_FREE: '1' }, run, apiUrl: LOCAL, timeoutMs: 100, pollMs: 50 })
    .catch((e: Error) => e);
  expect(String(vf)).toContain('organization <organization id> did not complete');
  expect(String(vf)).not.toContain(org);
  // A stopped seed fails at once with the restart hint.
  const stopped: ComposeRunner = async () => ({ code: 1, stdout: line('stopped', org), stderr: '' });
  await expect(demoSeed.waitForDemoSeed(org, { env: STANDALONE, run: stopped, apiUrl: LOCAL, timeoutMs: 10_000, pollMs: 50 }))
    .rejects.toThrow(/ended with status stopped; fix the cause, then run manage.py restart_demo_seeding/);
});

test('offline: a start that settles after the deadline still gets one status read before the timeout', async () => {
  const org = '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d';
  const calls: string[][] = [];
  const run: ComposeRunner = async (args) => {
    calls.push([...args]);
    // The start is slower than the whole timeout and reports queued; the seed is done by the next read.
    if (!args.includes('--wait')) { await sleep(300); return { code: 0, stdout: line('queued', org), stderr: '' }; }
    return { code: 0, stdout: line('completed', org), stderr: '' };
  };
  expect(demoSeed.startDemoSeed(org, { env: STANDALONE, run, apiUrl: LOCAL })).toBe('started');
  expect(await demoSeed.waitForDemoSeed(org, { env: STANDALONE, run, apiUrl: LOCAL, timeoutMs: 100, pollMs: 50 })).toBe('completed');
  expect(calls).toHaveLength(2);
  expect(calls[1]).toEqual(demoSeed.demoSeedArgs(org, {}, 1));
});
