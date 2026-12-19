// bin/loadtest end to end through the real run-profile.sh, with a fake `go`
// on PATH that records each call and can refuse like otlpbench does.
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const BIN = join(HERE, '..', 'bin', 'loadtest');
const PUBLICATION = join(HERE, 'report', 'testdata', 'publication.json');
const RUN_ID = '0123456789abcdef';

const FAKE_GO = `#!${process.execPath}
const fs = require('node:fs');
const argv = process.argv.slice(2);
const pick = ['BENCH_RUN_ID', 'BENCH_ALLOW_HOSTS', 'BENCH_ENCODING', 'BENCH_OTLP_URL', 'BENCH_VERIFY_CHECKPOINT'];
const env = Object.fromEntries(pick.filter((k) => process.env[k] !== undefined).map((k) => [k, process.env[k]]));
fs.appendFileSync(process.env.FAKE_GO_LOG, JSON.stringify({ argv, env }) + '\\n');
if (argv.includes('publish')) {
  const pub = JSON.parse(fs.readFileSync(process.env.FAKE_PUBLICATION, 'utf8'));
  pub.run_id = argv.at(-1).match(/collector-([0-9a-f]{16})\\.json$/)[1];
  fs.writeFileSync(argv[argv.indexOf('--json') + 1], JSON.stringify(pub));
  fs.writeFileSync(argv[argv.indexOf('--markdown') + 1], '');
  process.exit(0);
}
const grpc = argv.includes('--encoding') && argv[argv.indexOf('--encoding') + 1] === 'grpc';
if (process.env.FAKE_GO_REFUSE_GRPC && grpc && argv.includes('--run-id')) {
  // Refuse once the other processes are sending load.
  setTimeout(() => process.exit(2), 1500);
} else if (process.env.FAKE_GO_REFUSE && argv.includes('--run-id')) {
  console.error('error: load above smoke limits requires --confirm-load matching --run-id');
  process.exit(2);
} else if (process.env.FAKE_GO_PREFLIGHT && argv.includes('--out')) {
  // Like otlpbench: a result is written, but nothing was sent.
  fs.writeFileSync(argv[argv.indexOf('--out') + 1], JSON.stringify({ status: 'preflight-failed' }, null, 2));
  console.error('otlpbench: verification preflight: ClickHouse request failed (URL/credentials omitted)');
  process.exit(1);
} else if (process.env.FAKE_GO_SATURATE && argv.includes('--out')) {
  fs.writeFileSync(argv[argv.indexOf('--out') + 1], JSON.stringify({ status: 'measured-with-errors' }));
  process.exit(1);
} else if (process.env.FAKE_GO_HANG && argv.includes('--run-id')) {
  // Like \`go run\`: ignore SIGINT and wait for the real otlpbench child.
  process.on('SIGINT', () => {});
  const pidFile = process.env.FAKE_GO_HANG + '/' + argv[argv.indexOf('--run-id') + 1];
  const bench = require('node:child_process').spawn(process.execPath, ['-e',
    "process.on('SIGINT', () => process.exit(130)); require('fs').writeFileSync(process.argv[1], String(process.pid)); setInterval(() => {}, 1000);",
    pidFile], { stdio: 'inherit' });
  bench.on('exit', (code) => process.exit(code ?? 1));
}
`;

function setup() {
  const root = mkdtempSync(join(tmpdir(), 'bin-loadtest-'));
  mkdirSync(join(root, 'bin'));
  writeFileSync(join(root, 'bin', 'go'), FAKE_GO);
  chmodSync(join(root, 'bin', 'go'), 0o755);
  return root;
}

const runEnv = (root, env) => ({
  PATH: `${join(root, 'bin')}:${process.env.PATH}`,
  HOME: root,
  BENCH_PROJECT_ID: '11111111-1111-4111-8111-111111111111',
  BENCH_PROJECT_NAME: 'loadtest-synthetic',
  FAKE_GO_LOG: join(root, 'go.jsonl'),
  FAKE_PUBLICATION: PUBLICATION,
  LOADTEST_RESULTS: join(root, 'results'),
  ...env,
});

function run(root, args, env = {}) {
  const log = join(root, 'go.jsonl');
  const res = spawnSync('bash', [BIN, ...args], { encoding: 'utf8', env: runEnv(root, env) });
  const calls = existsSync(log) ? readFileSync(log, 'utf8').trim().split('\n').map((l) => JSON.parse(l)) : [];
  return { ...res, calls, loads: calls.filter((c) => c.argv.includes('--run-id')) };
}

const flag = (argv, name) => (argv.includes(name) ? argv[argv.indexOf(name) + 1] : undefined);

test('offline plan: guard values pass through unchanged and nothing executes', () => {
  const root = setup();
  const r = run(root, ['launch5k', '--run-id', RUN_ID, '--allow-host', 'otlp.stg.example', '--allow-host', 'ch.stg.example',
    '--confirm-remote', RUN_ID, '--confirm-load', RUN_ID]);
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.loads.length, 1);
  const [load] = r.loads;
  assert.equal(load.env.BENCH_RUN_ID, RUN_ID);
  assert.equal(load.env.BENCH_ALLOW_HOSTS, 'otlp.stg.example,ch.stg.example');
  assert.equal(flag(load.argv, '--allow-hosts'), 'otlp.stg.example,ch.stg.example');
  assert.equal(flag(load.argv, '--confirm-remote'), RUN_ID);
  assert.equal(flag(load.argv, '--confirm-load'), RUN_ID);
  assert.equal(flag(load.argv, '--rate'), '5000');
  assert.equal(flag(load.argv, '--duration'), '30m');
  assert.ok(!load.argv.includes('--execute'));
  assert.match(r.stderr, /offline plan only/);
  assert.ok(!existsSync(join(root, 'results')));
});

test('launch20k-req: 8 processes with derived run IDs, confirms re-issued per process, half over gRPC', () => {
  const root = setup();
  const r = run(root, ['launch20k-req', '--run-id', RUN_ID, '--confirm-load', RUN_ID, '--confirm-remote', 'ffffffffffffffff'],
    { BENCH_GRPC_URL: 'http://127.0.0.1:4317' });
  assert.equal(r.status, 0, r.stderr);
  assert.equal(r.loads.length, 8);
  const ids = r.loads.map((c) => flag(c.argv, '--run-id'));
  assert.equal(new Set(ids).size, 8);
  for (const [i, c] of r.loads.entries()) {
    assert.match(ids[i], /^[0-9a-f]{16}$/);
    assert.notEqual(ids[i], RUN_ID);
    assert.equal(c.env.BENCH_RUN_ID, ids[i]);
    assert.equal(flag(c.argv, '--confirm-load'), ids[i]);
    assert.equal(flag(c.argv, '--confirm-remote'), 'ffffffffffffffff', 'a confirm that is not the run ID is passed as given');
    assert.equal(flag(c.argv, '--batch-size'), '5');
    assert.equal(flag(c.argv, '--encoding'), i >= 4 ? 'grpc' : 'protobuf');
    if (i >= 4) assert.equal(flag(c.argv, '--endpoint'), 'http://127.0.0.1:4317');
  }
  const again = run(setup(), ['launch20k-req', '--run-id', RUN_ID]);
  assert.deepEqual(again.loads.map((c) => flag(c.argv, '--run-id')), ids, 'child IDs are deterministic');
});

test('a driver refusal is surfaced and stops the run', () => {
  const root = setup();
  const r = run(root, ['launch20k', '--run-id', RUN_ID, '--execute'], { FAKE_GO_REFUSE: '1' });
  assert.equal(r.status, 1);
  assert.match(r.stderr, /requires --confirm-load matching --run-id/);
  assert.match(r.stderr, /collector process 0123456789abcdef failed/);
  assert.ok(!r.calls.some((c) => c.argv.includes('publish')));
  assert.ok(!existsSync(join(root, 'results', RUN_ID, 'report.json')));
});

test('a parallel refusal names the failing process and its log', () => {
  const root = setup();
  const r = run(root, ['launch20k-req', '--run-id', RUN_ID, '--execute'], { FAKE_GO_REFUSE: '1' });
  assert.equal(r.status, 1);
  assert.match(r.stderr, /collector process [0-9a-f]{16} failed \(log: .*collector-[0-9a-f]{16}\.log\)/);
  assert.ok(!existsSync(join(root, 'results', RUN_ID, 'report.json')));
});

test('a failed preflight (result written, nothing sent) names the refusal and writes no report', () => {
  for (const profile of ['launch20k', 'launch20k-req']) {
    const root = setup();
    const r = run(root, [profile, '--run-id', RUN_ID, '--execute', '--confirm-load', RUN_ID], { FAKE_GO_PREFLIGHT: '1' });
    assert.equal(r.status, 1, profile);
    assert.match(r.stderr, /failed its preflight and sent no load/, profile);
    assert.match(r.stderr, /verification preflight: ClickHouse request failed/, profile);
    assert.doesNotMatch(r.stderr, /run window is unknown/, profile);
    assert.ok(!r.calls.some((c) => c.argv.includes('publish')), profile);
    assert.ok(!existsSync(join(root, 'results', RUN_ID, 'report.json')), profile);
  }
});

test('a saturated run (result written, exit 1) is still published and reported, then exits 1', () => {
  for (const profile of ['launch20k', 'launch20k-req']) {
    const root = setup();
    const r = run(root, [profile, '--run-id', RUN_ID, '--execute', '--confirm-load', RUN_ID], { FAKE_GO_SATURATE: '1' });
    assert.equal(r.status, 1, profile);
    assert.equal(r.calls.filter((c) => c.argv.includes('publish')).length, r.loads.length, profile);
    assert.ok(existsSync(join(root, 'results', RUN_ID, 'report.json')), profile);
    assert.match(r.stderr, /did not complete the profile cleanly/);
  }
});

const alive = (pid) => { try { process.kill(pid, 0); return true; } catch { return false; } };
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

for (const [profile, processes, signal] of [['launch20k-req', 8, 'SIGTERM'], ['launch20k', 1, 'SIGTERM'], ['launch20k-req', 8, 'SIGHUP']]) {
  test(`${signal} to an executed ${profile} run stops each otlpbench behind \`go run\` and exits`, async () => {
    const root = setup();
    const pidDir = join(root, 'pids');
    mkdirSync(pidDir);
    const child = spawn('bash', [BIN, profile, '--run-id', RUN_ID, '--execute', '--confirm-load', RUN_ID],
      { env: runEnv(root, { FAKE_GO_HANG: pidDir }), stdio: 'ignore' });
    const exited = new Promise((resolve) => child.on('exit', (code) => resolve(code)));
    for (let t = 0; readdirSync(pidDir).length < processes; t++) {
      assert.ok(t < 300, `all ${processes} load processes start`);
      await sleep(50);
    }
    await sleep(200);
    const benchPids = readdirSync(pidDir).map((f) => Number(readFileSync(join(pidDir, f), 'utf8')));
    child.kill(signal);
    const code = await Promise.race([exited, sleep(10000).then(() => 'timeout')]);
    if (code === 'timeout') child.kill('SIGKILL');
    const left = benchPids.filter(alive);
    for (const pid of left) process.kill(pid, 'SIGKILL');
    assert.equal(code, 130);
    assert.deepEqual(left, [], 'no otlpbench is left sending load');
    assert.ok(!existsSync(join(root, 'results', RUN_ID, 'report.json')));
  });
}

test('a process that refuses stops the others still sending load', async () => {
  const root = setup();
  const pidDir = join(root, 'pids');
  mkdirSync(pidDir);
  const child = spawn('bash', [BIN, 'launch20k-req', '--run-id', RUN_ID, '--execute', '--confirm-load', RUN_ID],
    { env: runEnv(root, { FAKE_GO_HANG: pidDir, FAKE_GO_REFUSE_GRPC: '1', BENCH_GRPC_URL: 'http://127.0.0.1:4317' }), stdio: 'ignore' });
  const exited = new Promise((resolve) => child.on('exit', (code) => resolve(code)));
  for (let t = 0; readdirSync(pidDir).length < 4; t++) {
    assert.ok(t < 300, 'the HTTP load processes start');
    await sleep(50);
  }
  await sleep(200);
  const benchPids = readdirSync(pidDir).map((f) => Number(readFileSync(join(pidDir, f), 'utf8')));
  const code = await Promise.race([exited, sleep(10000).then(() => 'timeout')]);
  if (code === 'timeout') child.kill('SIGKILL');
  const left = benchPids.filter(alive);
  for (const pid of left) process.kill(pid, 'SIGKILL');
  assert.equal(code, 1);
  assert.deepEqual(left, [], 'no otlpbench is left sending load');
});

test('executed run: publishes each process, sums them in one report, then refuses a reused run ID', () => {
  const root = setup();
  const r = run(root, ['launch20k-req', '--run-id', RUN_ID, '--execute', '--confirm-load', RUN_ID, '--backend-image', 'backend:abc']);
  assert.equal(r.status, 0, r.stderr);
  const dir = join(root, 'results', RUN_ID);
  for (const c of r.loads) {
    const child = flag(c.argv, '--run-id');
    assert.ok(c.argv.includes('--execute'));
    assert.equal(flag(c.argv, '--out'), join(dir, `collector-${child}.json`));
    assert.equal(c.env.BENCH_VERIFY_CHECKPOINT, join(dir, `collector-${child}.checkpoint`));
  }
  const publishes = r.calls.filter((c) => c.argv.includes('publish'));
  assert.equal(publishes.length, 8);
  assert.ok(publishes.every((c) => flag(c.argv, '--telemetry').endsWith('.json.telemetry.jsonl')));
  assert.ok(publishes.every((c) => flag(c.argv, '--min-sustained') === '30m'), 'a 30-minute launch step can publish a headline');
  const report = JSON.parse(readFileSync(join(dir, 'report.json'), 'utf8'));
  assert.equal(report.collector_load.publications, 8);
  assert.equal(report.collector_load.offered_spans_per_second, 20000);
  assert.equal(report.revisions.backend_image, 'backend:abc');

  const reused = run(root, ['smoke', '--run-id', RUN_ID, '--execute']);
  assert.equal(reused.status, 2);
  assert.match(reused.stderr, /exists; use a new run ID/);
});

test('bad arguments are refused before any driver runs', () => {
  for (const args of [['smoke', '--run-id', 'not-hex'], ['smoke'], ['../x', '--run-id', RUN_ID], ['smoke', '--run-id', RUN_ID, '--bogus']]) {
    const r = run(setup(), args);
    assert.equal(r.status, 2, args.join(' '));
    assert.equal(r.calls.length, 0);
  }
});
