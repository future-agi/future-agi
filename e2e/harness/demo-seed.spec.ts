import { test, expect, type APIRequestContext } from '@playwright/test';
import { demoSeedArgs, demoSeedSkip, startDemoSeed, waitForDemoSeed, type ComposeResult, type ComposeRunner } from '../lib/demo-seed';
import { provisionActor } from '../lib/provisioning';

// Offline contract for lib/demo-seed.ts: the compose exec is stubbed, no stack is reached.
// waitForDemoSeed without a start in this process reads the status with --wait 15 (one
// bounded read); harness/demo-seed-async.spec.ts covers start-then-wait.
const ORG = '0b3c8f9e-1d2a-4c5b-9e8f-7a6b5c4d3e2f';
const OTHER = '9f8e7d6c-5b4a-4321-8fed-cba987654321';
const STANDALONE = { E2E_STACK: 'standalone' } as const;
const LOCAL = 'http://localhost:8100';
const line = (status: string, org = ORG) => JSON.stringify({ org_id: org, request_id: '1f2e3d4c-5b6a-4789-8abc-def012345678', status });
const EXPECTED_ARGS = ['compose', 'exec', '-T', 'app', 'env', 'NO_STARTUP_DB_MUTATIONS=false', 'python', 'manage.py',
  'seed_demo_workspace', '--org', ORG, '--wait', '15', '--json'];
const REFUSAL = 'CommandError: Database changes are not authorized in this process. Run it with ...';

function stub(...results: ComposeResult[]) {
  const calls: string[][] = [];
  const run: ComposeRunner = async (args) => { calls.push([...args]); return results.shift() ?? { code: 0, stdout: '', stderr: '' }; };
  return { calls, run };
}

test('offline: waiting for the demo seed execs seed_demo_workspace --org <uuid> --wait 15 --json in app, local mode, no operator pair', async () => {
  const { calls, run } = stub({ code: 0, stdout: `${line('completed')}\n`, stderr: '' });
  const logs: string[] = [];
  expect(await waitForDemoSeed(ORG, { env: STANDALONE, run, log: (l) => logs.push(l), apiUrl: LOCAL })).toBe('completed');
  expect(calls).toEqual([EXPECTED_ARGS]);
  expect(calls[0].join(' ')).not.toMatch(/SERVICE_TYPE|STARTUP_DB_MUTATION_MODE|bootstrap|operator/);
  expect(logs).toEqual([]);
  // The runner's own value passes through ({NO_STARTUP_DB_MUTATIONS:-false}); empty counts as unset.
  expect(demoSeedArgs(ORG, { NO_STARTUP_DB_MUTATIONS: 'true' })).toContain('NO_STARTUP_DB_MUTATIONS=true');
  expect(demoSeedArgs(ORG, { NO_STARTUP_DB_MUTATIONS: '' })).toContain('NO_STARTUP_DB_MUTATIONS=false');
  expect(() => demoSeedArgs('not-a-uuid; rm -rf /', {})).toThrow('not a UUID');
  // startDemoSeed sends no --wait.
  expect(demoSeedArgs(ORG, {})).toEqual(EXPECTED_ARGS.filter((a) => a !== '--wait' && a !== '15'));
});

test('offline: demo seed reads the status line after a settings line, and only the one for its org', async () => {
  const ok = stub({ code: 0, stdout: `settings: loaded\n${line('completed')}\n`, stderr: '' });
  expect(await waitForDemoSeed(ORG, { env: STANDALONE, run: ok.run, apiUrl: LOCAL })).toBe('completed');
  const foreign = stub({ code: 0, stdout: `${line('completed', OTHER)}\n`, stderr: '' });
  await expect(waitForDemoSeed(ORG, { env: STANDALONE, run: foreign.run, apiUrl: LOCAL })).rejects.toThrow('printed no status (exit 0)');
});

test('offline: demo seed opt-out and non-Standalone targets never exec', async () => {
  for (const [env, apiUrl, why] of [
    [{ ...STANDALONE, E2E_DEMO_SEED: '0' }, LOCAL, 'opt-out'],
    [{}, LOCAL, 'not-standalone'],
    [{ E2E_STACK: 'distributed' }, LOCAL, 'not-standalone'],
    [STANDALONE, 'https://staging.example.test', 'not-standalone'],
  ] as const) {
    const { calls, run } = stub();
    expect(demoSeedSkip(env, apiUrl)).toBe(why);
    expect(startDemoSeed(ORG, { env, run, apiUrl })).toBe('skipped');
    expect(await waitForDemoSeed(ORG, { env, run, apiUrl })).toBe('skipped');
    expect(calls).toEqual([]);
  }
  expect(demoSeedSkip({ ...STANDALONE, E2E_DEMO_SEED: '1' }, LOCAL)).toBeNull();
});

test('offline: NO_STARTUP_DB_MUTATIONS set: the command refuses, one value-free skip line, no failure', async () => {
  for (const value of ['true', '1']) {
    const { calls, run } = stub({ code: 1, stdout: '', stderr: REFUSAL });
    const logs: string[] = [];
    const env = { ...STANDALONE, NO_STARTUP_DB_MUTATIONS: value };
    expect(await waitForDemoSeed(ORG, { env, run, log: (l) => logs.push(l), apiUrl: LOCAL })).toBe('skipped');
    expect(calls).toEqual([EXPECTED_ARGS.map((a) => (a === 'NO_STARTUP_DB_MUTATIONS=false' ? `NO_STARTUP_DB_MUTATIONS=${value}` : a))]);
    expect(logs).toEqual(['Demo workspace seed skipped: NO_STARTUP_DB_MUTATIONS is set. Seed it later with: '
      + `bin/e2e compose exec -T app env NO_STARTUP_DB_MUTATIONS=false python manage.py seed_demo_workspace --org ${ORG} --wait 120 --json`]);
  }
  // Value-free runs never name the org id.
  const logs: string[] = [];
  const { run } = stub({ code: 1, stdout: '', stderr: REFUSAL });
  await waitForDemoSeed(ORG, { env: { ...STANDALONE, NO_STARTUP_DB_MUTATIONS: 'true', E2E_VALUE_FREE: '1' },
    run, log: (l) => logs.push(l), apiUrl: LOCAL });
  expect(logs).toHaveLength(1);
  expect(logs[0]).not.toContain(ORG);
  expect(logs[0]).toContain('--org <organization id>');
});

test('offline: a seed that does not complete throws, naming the status and the re-run command', async () => {
  for (const [result, message] of [
    [{ code: 1, stdout: line('stopped'), stderr: 'The demo seed stopped' }, /ended with status stopped; fix the cause, then run manage.py restart_demo_seeding/],
    [{ code: 1, stdout: line('in_flight'), stderr: 'still running' }, /did not complete within 200 ms \(last status: in_flight\); re-run: bin\/e2e compose exec/],
    [{ code: 0, stdout: line('queued'), stderr: '' }, /did not complete within 200 ms \(last status: queued\)/],
    [{ code: 1, stdout: '', stderr: REFUSAL }, /printed no status \(exit 1\)/],
    [{ code: 125, stdout: 'not json', stderr: 'no such service' }, /printed no status \(exit 125\)/],
  ] as const) {
    // The same answer on every read, so a seed still queued or in flight runs into the timeout.
    const run: ComposeRunner = async () => result;
    const error = await waitForDemoSeed(ORG, { env: STANDALONE, run, apiUrl: LOCAL, timeoutMs: 200, pollMs: 50 }).then(() => null, (e: Error) => e);
    expect(error?.message).toMatch(message);
    expect(error?.message).toContain(`seed_demo_workspace --org ${ORG} --wait 120 --json`);
    expect(error?.message).toContain('E2E_DEMO_SEED=0');
    // The command's own output is withheld.
    expect(error?.message).not.toContain(result.stderr || '\u0000');
  }
  const { run } = stub({ code: 1, stdout: line('stopped'), stderr: '' });
  const vf = await waitForDemoSeed(ORG, { env: { ...STANDALONE, E2E_VALUE_FREE: '1' }, run, apiUrl: LOCAL }).catch((e: Error) => e);
  expect(String(vf)).not.toContain(ORG);
});

// provisionActor: the seed starts last, after every credential is minted, and only for the org it signed up.
// Each provisioned org is its own (a start is recorded per org for the worker's lifetime).
const PROVISIONED = ['2a1b0c9d-8e7f-4a6b-9c5d-4e3f2a1b0c9d', '4c3d2e1f-0a9b-4c8d-8e7f-6a5b4c3d2e1f', '1d0e9f8a-7b6c-4d5e-af4b-3c2d1e0f9a8b'];
function stubRequest(calls: string[], org = ORG) {
  return {
    post: async (url: string) => {
      const path = new URL(url).pathname;
      calls.push(path);
      const body = path === '/accounts/token/' ? { access: 'seed-fixture-access', refresh: 'seed-fixture-refresh' }
        : path === '/accounts/key/generate_secret_key/' ? { status: true, result: { api_key: 'seed-fixture-public', secret_key: 'seed-fixture-secret' } } : {};
      return { status: () => 200, text: async () => JSON.stringify(body) };
    },
    get: async (url: string) => {
      calls.push(new URL(url).pathname);
      return { status: () => 200, text: async () => JSON.stringify({ organization: { id: org }, default_workspace_id: 'seed-workspace' }) };
    },
  } as unknown as APIRequestContext;
}

test('offline: provisionActor starts the seed last on Standalone without waiting; demoSeed:false; a failed seed fails the wait', async () => {
  const saved = { stack: process.env.E2E_STACK, seed: process.env.E2E_DEMO_SEED, vf: process.env.E2E_VALUE_FREE,
    mut: process.env.NO_STARTUP_DB_MUTATIONS };
  process.env.E2E_STACK = 'standalone';
  delete process.env.E2E_DEMO_SEED; delete process.env.E2E_VALUE_FREE; delete process.env.NO_STARTUP_DB_MUTATIONS;
  try {
    test.skip(demoSeedSkip(process.env) !== null, 'E2E_API_URL is not the local stack');
    const calls: string[] = [];
    const seeded: string[][] = [];
    const [first, second, third] = PROVISIONED;
    const seedRunner: ComposeRunner = async (args) => {
      calls.push('demo-seed'); seeded.push([...args]); return { code: 0, stdout: line('completed', first), stderr: '' }; };
    const actor = await provisionActor(stubRequest(calls, first), 'seed', { seedRunner });
    expect(calls).toEqual(['/accounts/e2e/clean-signup/', '/accounts/token/', '/accounts/user-info/',
      '/accounts/key/generate_secret_key/', 'demo-seed']);
    expect(seeded).toEqual([demoSeedArgs(first, {})]);
    expect(actor.demoSeed).toBe('started');
    // The start already reported completed: waiting reads nothing more.
    expect(await waitForDemoSeed(first, { run: seedRunner })).toBe('completed');
    expect(seeded).toHaveLength(1);

    const off: string[] = [];
    expect((await provisionActor(stubRequest(off, second), 'seed', { demoSeed: false, seedRunner })).demoSeed).toBe('skipped');
    expect(off).not.toContain('demo-seed');

    // A seed that stops no longer fails provisioning; the spec that waits for the demo data fails.
    const stopped: ComposeRunner = async () => ({ code: 1, stdout: line('stopped', third), stderr: '' });
    expect((await provisionActor(stubRequest([], third), 'seed', { seedRunner: stopped })).demoSeed).toBe('started');
    await expect(waitForDemoSeed(third, { run: stopped })).rejects.toThrow(/demo seed .* ended with status stopped/);
  } finally {
    for (const [key, value] of [['E2E_STACK', saved.stack], ['E2E_DEMO_SEED', saved.seed], ['E2E_VALUE_FREE', saved.vf],
      ['NO_STARTUP_DB_MUTATIONS', saved.mut]] as const) {
      if (value === undefined) delete process.env[key]; else process.env[key] = value;
    }
  }
});
