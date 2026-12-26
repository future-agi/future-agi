import assert from 'node:assert/strict';
import childProcess from 'node:child_process';
import { readFileSync } from 'node:fs';
import { unzipSync } from 'fflate';
import { businessLedger } from '../lib/skills-r3/j2-oracle.mjs';
import { attachGuest } from '../lib/skills-r3/j6-guest.mjs';
import { registerHooks } from 'node:module';
import test from 'node:test';

const seed = new URL('../lib/simulate-seed.ts', import.meta.url).href;
registerHooks({
  resolve(specifier, context, next) {
    if (context.parentURL === seed && specifier.startsWith('./')) return next(`${specifier}.ts`, context);
    return next(specifier, context);
  },
});
const { runSeedScript, runEnvironmentScript, landEvidenceBatch } = await import(seed);
const { runDocker } = await import('../lib/docker-command.ts');

test('private Docker failures omit child arguments and partial output, including in the cause', (t) => {
  const failure = Object.assign(new Error('private arguments'), { code: 'ETIMEDOUT', stdout: 'private output' });
  t.mock.method(childProcess, 'execFileSync', () => { throw failure; });
  const probe = () => runDocker('Read fixture mail in backend', [], { privateDiagnostics: true });
  assert.throws(probe, (error) => {
    assert.match(error.message, /Read fixture mail in backend timed out/);
    assert.equal(error.cause.message, 'spawnSync docker ETIMEDOUT');
    assert.equal(error.cause.stdout, undefined);
    return true;
  });
  failure.code = 'ENOENT';
  Object.assign(failure, { status: 137, signal: 'SIGKILL' });
  assert.throws(probe, { message: 'Read fixture mail in backend failed (status=137, signal=SIGKILL)' });
  assert.throws(() => runDocker('Public probe in backend', []), (error) => error === failure);
});

test('seed copy, execution and evidence landing have separate deadlines', (t) => {
  const calls = [];
  t.mock.method(childProcess, 'execFileSync', (file, [command], { timeout, killSignal }) => {
    assert.equal(file, 'docker');
    assert.equal(killSignal, 'SIGKILL');
    calls.push([command, timeout]);
    return 'seed log\n{"drafted":[]}\n';
  });
  const previous = process.env.SIMULATE_SEED_CONTAINER;
  process.env.SIMULATE_SEED_CONTAINER = 'fixture-backend';
  t.after(() => {
    if (previous === undefined) delete process.env.SIMULATE_SEED_CONTAINER;
    else process.env.SIMULATE_SEED_CONTAINER = previous;
  });
  assert.deepEqual(runSeedScript('fixture-backend', 'seed.py', 'seed.py', {}), { drafted: [] });
  assert.deepEqual(landEvidenceBatch({ importId: 'import' }), { drafted: [] });
  assert.deepEqual(calls, [['cp', 30_000], ['exec', 120_000], ['cp', 30_000], ['exec', 240_000]]);
});

test('the copied environment archive contains the entry point and its source fixture', (t) => {
  const main = 'from fixture_github_source import fixture_github_source\n';
  const calls = [];
  t.mock.method(childProcess, 'execFileSync', (_file, args) => {
    calls.push(args[0]);
    if (args[0] === 'cp') {
      assert.equal(args[2], 'fixture-backend:/tmp/seed.pyz');
      const entries = unzipSync(readFileSync(args[1]));
      assert.deepEqual(Object.keys(entries).sort(), ['__main__.py', 'fixture_github_source.py']);
      assert.equal(Buffer.from(entries['__main__.py']).toString(), main);
      assert.deepEqual(Buffer.from(entries['fixture_github_source.py']), readFileSync(new URL('../lib/fixture_github_source.py', import.meta.url)));
    } else {
      assert.equal(args[1], 'fixture-backend');
      assert.match(args.at(-1), /python \/tmp\/seed\.pyz$/);
    }
    return '{}';
  });
  assert.deepEqual(runEnvironmentScript('fixture-backend', main, 'seed.pyz', {}), {});
  assert.deepEqual(calls, ['cp', 'exec']);
});

test('business ledger timeouts identify the probe and container', (t) => {
  t.mock.method(childProcess, 'execFileSync', (_file, _args, options) => {
    assert.equal(options.timeout, 30_000);
    assert.equal(options.killSignal, 'SIGKILL');
    throw Object.assign(new Error(), { code: 'ETIMEDOUT' });
  });
  assert.throws(() => businessLedger('fixture-runtime'), { message: 'Read business ledger in fixture-runtime timed out after 30000 ms' });
});

test('a guest file probe distinguishes absence from a killed Docker client', async (t) => {
  const guest = attachGuest({ names: { guest: 'fixture-guest' }, control: 'http://127.0.0.1:1', token: 'x'.repeat(32) });
  let failure = { code: 1 };
  t.mock.method(childProcess, 'execFile', (_file, args, options, callback) => {
    assert.deepEqual(args, ['exec', 'fixture-guest', 'test', '-e', '/state/result']);
    assert.equal(options.timeout, 30_000);
    assert.equal(options.killSignal, 'SIGKILL');
    callback(failure, '', '');
  });
  assert.equal(await guest.exists('/state/result'), false);
  failure = { code: null, killed: true, signal: 'SIGKILL' };
  await assert.rejects(guest.exists('/state/result'), { message: 'Check guest file in fixture-guest timed out after 30000 ms' });
});

for (const command of ['cp', 'exec']) {
  test(`a ${command} timeout identifies the script and container`, (t) => {
    const timeout = Object.assign(new Error('spawnSync docker ETIMEDOUT'), { code: 'ETIMEDOUT' });
    t.mock.method(childProcess, 'execFileSync', (_file, [op]) => {
      if (op === command) throw timeout;
      return '';
    });
    assert.throws(() => runSeedScript('fixture-backend', 'seed.py', 'seed.py', { SEED_OPERATION: 'baseline' }),
      { message: command === 'cp' ? /Copy seed\.py to fixture-backend timed out/ : /Run seed\.py \(baseline\) in fixture-backend timed out/,
        cause: timeout });
  });
}
