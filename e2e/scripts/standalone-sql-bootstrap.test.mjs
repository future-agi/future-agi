import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import YAML from 'yaml';

const root = fileURLToPath(new URL('../../', import.meta.url));
const services = async file => YAML.parse(await readFile(path.join(root, file), 'utf8'), {
  customTags: ['!reset', '!override'].map(tag => ({ tag, collection: 'seq', resolve: value => value })),
  merge: true,
}).services;
const SIGNING = 'TRAJECTDB_OIDC_HS256_SECRET';

// SQL Workbench reads with tokens the app signs for one project, so it has no database account to
// create: the app and TrajectDB must hold the same secret, and no overlay may give one of them its own.
test('both stacks give the SQL Workbench and TrajectDB one signing secret and create no database user', async () => {
  for (const [base, overlay, readers] of [
    ['docker-compose.yml', 'e2e/stack/docker-compose.standalone-e2e.yml', ['app']],
    ['docker-compose.distributed.yml', 'e2e/stack/docker-compose.e2e.yml', ['backend', 'worker-sql-workbench']],
  ]) {
    const compose = await services(base), extra = await services(overlay);
    const secret = compose.trajectdb.environment[SIGNING];
    assert.match(secret, /^\$\{TRAJECTDB_OIDC_HS256_SECRET:-/, 'bin/e2e replaces the published default');
    for (const name of readers) assert.equal(compose[name].environment[SIGNING], secret, `${base} ${name}`);
    for (const [name, service] of Object.entries(extra)) {
      assert.ok(!(SIGNING in (service?.environment ?? {})), `${overlay} ${name} overrides the secret`);
      assert.ok(!/sql-workbench-bootstrap/.test(name));
    }
  }
  const standalone = (await services('e2e/stack/docker-compose.standalone-e2e.yml')).app;
  assert.deepEqual(standalone.env_file, []);
  assert.equal(standalone.environment.FUTURE_AGI_E2E_FIXTURE, undefined);
});

// Exercise the real CLI with fake external commands, never a Docker daemon or
// network. Successful probes are immediate; failures must stop setup, not retry.
async function runUp(t, { stack = 'standalone', failure = '', indexes = '2', env = {} } = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'standalone-sql-bootstrap-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const log = path.join(dir, 'calls.jsonl');
  await writeFile(log, '');
  const prelude = `#!${process.execPath}
const fs = require('node:fs');
const args = process.argv.slice(2);
const record = value => fs.appendFileSync(process.env.CALL_LOG, JSON.stringify(value) + '\\n');
`;
  await writeFile(path.join(dir, 'docker'), `${prelude}
if (args.includes('exec') && args.includes('tracer.services.derived_metrics.schema_install')) {
  record({ kind: 'metrics', args });
  if (process.env.FAIL_AT === 'metrics') process.exit(45);
  console.log('metrics schema applied');
} else if (args.includes('up')) {
  record({ kind: 'up', args, port: process.env.TRAJECTDB_PORT, key: process.env.TRAJECTDB_API_KEY,
    secret: process.env.TRAJECTDB_OIDC_HS256_SECRET });
  if (process.env.FAIL_AT === 'up') process.exit(43);
} else if (args.includes('ps')) {
  // The boot-failure report lists the containers: here only the Standalone app.
  record({ kind: 'ps', args });
  console.log('app-id');
} else if (args[0] === 'inspect' && args[1] === '--format' && args[2].includes('RestartCount')) {
  // An application container: the report prints its state line and reads no
  // logs, so a later \`docker logs\` lands in unexpected-docker.
  record({ kind: 'inspect', args });
  console.log('app /futureagi-e2e-standalone-app-1 restarting 1 1 unhealthy false');
} else {
  record({ kind: 'unexpected-docker', args });
  process.exit(99);
}
`, { mode: 0o755 });
  await writeFile(path.join(dir, 'curl'), `${prelude}
let kind;
if (args.some(arg => arg.includes('/health/'))) kind = 'backend';
else if (args.some(arg => arg.includes('FROM spans'))) kind = 'spans';
else if (args.some(arg => arg.includes('fi_observed_attribute_keys'))) { kind = 'indexes'; console.log(process.env.INDEXES); }
// The in-app gateway's readiness: ready, with no start-up budget hold.
else if (args.includes('http://localhost:28090/readyz')) { kind = 'gateway'; console.log('{"status":"ready"}'); }
else if (args.includes('http://localhost:3100/')) kind = 'frontend';
else { record({ kind: 'unexpected-curl', args }); process.exit(99); }
record({ kind, args });
if (process.env.FAIL_AT === kind) process.exit(44);
`, { mode: 0o755 });
  const inherited = Object.fromEntries(Object.entries(process.env)
    .filter(([key]) => !/^(E2E_)?TRAJECTDB_/.test(key)));
  const result = spawnSync('/bin/bash', [path.join(root, 'bin/e2e'), 'up'], {
    cwd: root,
    // HOME holds the secrets bin/e2e makes for a stack.
    env: { ...inherited, HOME: dir, PATH: `${dir}:${process.env.PATH}`, E2E_STACK: stack,
      E2E_HOST_UPDATE_STATUS_DIR: path.join(dir, 'host-update'), CALL_LOG: log, FAIL_AT: failure, INDEXES: indexes, ...env },
    encoding: 'utf8', timeout: 10_000,
  });
  assert.equal(result.error, undefined);
  const calls = (await readFile(log, 'utf8')).trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
  return { ...result, calls };
}

test('standalone up checks TrajectDB with the stack key and applies the Metrics schema before ready', async t => {
  const result = await runUp(t);
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(result.calls.map(call => call.kind), ['up', 'backend', 'spans', 'indexes', 'metrics', 'gateway', 'frontend']);
  const [up] = result.calls;
  assert.deepEqual(up.args.slice(up.args.indexOf('up')), ['up', '-d', '--wait', '--wait-timeout', '1200',
    'app', 'postgres', 'trajectdb', 'trajectdb-pg-mirror', 'mock-llm', 'mock-google', 'code-executor', 'link-canary', 'link-worker-canary']);
  // A key and a signing secret of this stack's own, never the published Compose defaults.
  assert.equal(up.port, '24318');
  for (const value of [up.key, up.secret]) assert.match(value, /^[0-9a-f]{64}$/);
  assert.notEqual(up.key, up.secret);
  for (const kind of ['spans', 'indexes']) {
    const { args } = result.calls.find(call => call.kind === kind);
    assert.ok(args.includes(`Authorization: Bearer ${up.key}`), kind);
    assert.equal(args.at(-1), 'http://localhost:24318/', kind);
  }
  assert.ok(!`${result.stdout}${result.stderr}`.includes(up.key), 'the key is not printed');
  // The Metrics schema: the packaged installer in the app container, with the app's own connection
  // settings (metrics-schema-bootstrap.test.mjs pins the same command in the Distributed job).
  const metrics = result.calls.find(call => call.kind === 'metrics');
  assert.deepEqual(metrics.args.slice(0, metrics.args.indexOf('exec')), up.args.slice(0, up.args.indexOf('up')));
  assert.deepEqual(metrics.args.slice(metrics.args.indexOf('exec')), ['exec', '-T', '-w', '/app/backend',
    '-e', 'FI_MIGRATION_USER=e2e-metrics-schema-bootstrap', '-e', 'FUTURE_AGI_TELEMETRY_DISABLED=true',
    '-e', 'FUTURE_AGI_TELEMETRY_URL=http://127.0.0.1:9', 'app',
    'python', '-m', 'tracer.services.derived_metrics.schema_install', '--apply']);
  assert.match(result.stdout, /metrics schema applied[\s\S]*E2E stack ready:/);
});

for (const [failure, status, expectedCalls] of [
  ['up', 43, ['up', 'ps', 'inspect']],
  ['spans', 1, ['up', 'backend', 'spans']],
  ['indexes', 1, ['up', 'backend', 'spans', 'indexes']],
  ['metrics', 45, ['up', 'backend', 'spans', 'indexes', 'metrics']],
]) {
  test(`standalone up fails closed at ${failure} without claiming readiness or retrying`, async t => {
    const result = await runUp(t, { failure });
    assert.equal(result.status, status, result.stderr);
    assert.deepEqual(result.calls.map(call => call.kind), expectedCalls);
    assert.doesNotMatch(result.stdout, /E2E stack ready:/);
  });
}

test('standalone up stops when TrajectDB answers but an observed-attribute index is missing', async t => {
  const result = await runUp(t, { indexes: '1' });
  assert.equal(result.status, 1);
  assert.deepEqual(result.calls.map(call => call.kind), ['up', 'backend', 'spans', 'indexes']);
  assert.match(result.stdout, /Observed attribute indexes missing/);
});

test('up keeps a TrajectDB port and key the caller exports', async t => {
  const result = await runUp(t, { env: { TRAJECTDB_PORT: '24999', TRAJECTDB_API_KEY: 'caller-key' } });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual([result.calls[0].port, result.calls[0].key], ['24999', 'caller-key']);
  const spans = result.calls.find(call => call.kind === 'spans');
  assert.ok(spans.args.includes('Authorization: Bearer caller-key'));
  assert.equal(spans.args.at(-1), 'http://localhost:24999/');
});

test('distributed up leaves the Metrics schema to its Compose job', async t => {
  const result = await runUp(t, { stack: 'distributed' });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(result.calls.map(call => call.kind), ['up', 'backend', 'spans', 'indexes', 'frontend']);
  assert.match(result.stdout, /E2E stack ready:/);
});
