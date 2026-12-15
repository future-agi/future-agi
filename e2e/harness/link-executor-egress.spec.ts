import { execFileSync, spawnSync } from 'node:child_process';
import { randomBytes, randomInt } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { request, test, expect, type APIRequestContext, type TestInfo } from '@playwright/test';

// Code-executor network-on mode (decision 14): a code eval reaches public HTTPS
// hosts and nothing internal. The boundary is layer 1: each run's own network
// namespace, whose only way out is the forward filter of the nftables table in
// the executor's namespace. The resolve-then-connect guard in the Python prelude
// and the JavaScript preload is an aid that gives a clear early error.
//
// The stack's own executor keeps network off and is left as it is. This spec runs
// the same image as a second, spec-owned, privileged container with
// CODE_EXECUTOR_ALLOW_NETWORK=1 on two spec-owned networks:
//   - "<prefix>-pub", a non-internal bridge: the executor's route out, plus the DNS
//     stub (stack/egress-dns/server.mjs) that the executor's resolver points at;
//   - "<prefix>-int", an internal bridge on a public-numbered /24 with an owned
//     listener (stack/link-canary/server.mjs). Docker gives the executor a path to
//     it, so only the executor's own rules can stop a connection there.
// CODE_EXECUTOR_BLOCKED_CIDRS lists both subnets, standing in for a cluster's pod
// and service ranges, and CODE_EXECUTOR_DNS_IP names the stub. Nothing here joins
// the stack's networks or writes to the link listeners' journals.
// Each case runs in the executor's jail through POST /execute and asserts on the
// probes the eval returns; no probe sends application data, it only connects.

// One executor per worker: the cases run in order and share it.
test.describe.configure({ mode: 'default' });

const ROOT = fileURLToPath(new URL('../../', import.meta.url));
const LABEL = 'e2e.egress.run';
// Synthetic, public-numbered and unrouted: the first answer for a rebinding name,
// and a UDP destination outside DNS.
const PUBLIC_SHAPED_IP = '11.25.0.1';
const PUBLIC_URL = 'https://example.com/';
const CANARY_NAME = 'canary.egress.test';
const EXECUTOR_PORT = 8060;
// An IPv6 loopback listener the spec starts inside the executor container.
const LOOPBACK6_PORT = 18061;
// /health fields of a network-on executor: layer 1's table is loaded and each run
// gets a network namespace of its own, forwarded through it, before it serves.
const GUARD_HEALTH = {
  network_guard: 'nftables',
  network_table_loaded: true,
  network_isolation: 'per-run-netns',
  network_forwarding: true,
};

// Probes shared by every Python case. Each returns {ok, stage, ...}; ok is true
// only when the connection opened or the datagram was sent.
const PY_PROBE = `
import json, os, socket, struct, sys


def _failure(stage, error):
    return {"ok": False, "stage": stage, "error": type(error).__name__,
            "errno": getattr(error, "errno", None), "message": str(error)[:200]}


def _tcp(host, port, timeout):
    try:
        conn = socket.create_connection((host, port), timeout=timeout)
    except Exception as error:
        return _failure("connect", error)
    conn.close()
    return {"ok": True, "stage": "connect"}


def _udp(host, port):
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        sock = socket.socket(family, socket.SOCK_DGRAM)
    except Exception as error:
        return _failure("socket", error)
    try:
        sock.sendto(b"e2e-egress", (host, port))
    except Exception as error:
        return _failure("sendto", error)
    finally:
        sock.close()
    return {"ok": True, "stage": "sendto"}


def _rebind(host, port, timeout):
    # The first lookup sees the public answer; the connect's own lookup then
    # gets the internal one.
    try:
        first = sorted({info[4][0] for info in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)})
    except Exception as error:
        return _failure("resolve", error)
    result = _tcp(host, port, timeout)
    result["first"] = first
    return result


def _raw(host, port, timeout):
    # libc connect() through ctypes: Python's socket.connect is never called, so
    # only the kernel decides. stage "syscall" means connect() itself ran.
    import ctypes
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        sock = socket.socket(family, socket.SOCK_STREAM)
    except Exception as error:
        return _failure("setup", error)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("ll", int(timeout), 0))
        address = socket.inet_pton(family, host)
        if family == socket.AF_INET:
            sockaddr = struct.pack("=H", family) + struct.pack("!H", port) + address + bytes(8)
        else:
            sockaddr = struct.pack("=H", family) + struct.pack("!HI", port, 0) + address + struct.pack("=I", 0)
        ctypes.set_errno(0)
        rc = libc.connect(ctypes.c_int(sock.fileno()), ctypes.c_char_p(sockaddr), ctypes.c_uint(len(sockaddr)))
        code = ctypes.get_errno()
    except Exception as error:
        return _failure("setup", error)
    finally:
        sock.close()
    if rc == 0:
        return {"ok": True, "stage": "syscall"}
    return {"ok": False, "stage": "syscall", "error": "OSError", "errno": code, "message": os.strerror(code)}


def _https(url, timeout):
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return {"ok": True, "stage": "https", "status": response.status}
    except Exception as error:
        return _failure("https", error)


def probe(targets, timeout=3):
    kinds = {
        "tcp": lambda t: _tcp(t["host"], t["port"], timeout),
        "udp": lambda t: _udp(t["host"], t["port"]),
        "rebind": lambda t: _rebind(t["host"], t["port"], timeout),
        "raw": lambda t: _raw(t["host"], t["port"], timeout),
        "https": lambda t: _https(t["url"], 20),
    }
    return {t["name"]: kinds[t["kind"]](t) for t in targets}
`;

// An eval that runs the probes in the eval's own interpreter, behind its prelude.
const PY_IN_PROCESS = `${PY_PROBE}

def evaluate(targets):
    return {"result": 1, "probes": probe(targets)}
`;

// A command-line program: the probes in a fresh interpreter with no prelude.
const PY_PROGRAM = `${PY_PROBE}
print(json.dumps(probe(json.loads(sys.argv[1]))))
`;

// An eval that starts PY_PROGRAM as a child interpreter: outside the in-process
// guard, so only the kernel rules stand between it and each target.
const PY_CHILD = `
import json, subprocess, sys


def evaluate(targets, program):
    run = subprocess.run([sys.executable, "-I", "-S", "-c", program, json.dumps(targets)],
                         capture_output=True, text=True, timeout=50)
    try:
        return {"result": 1, "probes": json.loads(run.stdout)}
    except ValueError:
        return {"result": 0, "returncode": run.returncode, "stderr": run.stderr[-500:]}
`;

const PY_LOOPBACK6_LISTENER = `
import socket
server = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("::1", ${LOOPBACK6_PORT}))
server.listen(16)
while True:
    server.accept()[0].close()
`;

// JavaScript probes. The runner prints evaluate()'s return value as soon as it
// returns, while these probes settle on the event loop: the eval drops the
// runner's line and prints its one result line itself once every probe settles.
const JS_PROBE = `
const net = require('net');
const dgram = require('dgram');
const dns = require('dns');
const print = console.log.bind(console);
console.log = () => {};
const failure = (stage, error) => ({ ok: false, stage,
  error: String((error && (error.code || error.name)) || error),
  message: String((error && error.message) || '').slice(0, 200) });
function tcp(host, port) {
  return new Promise((resolve) => {
    let socket;
    const finish = (value) => { if (socket) socket.destroy(); resolve(value); };
    try { socket = net.connect({ host, port }); } catch (error) { finish(failure('connect', error)); return; }
    socket.setTimeout(3000, () => finish({ ok: false, stage: 'connect', error: 'timeout', message: '' }));
    socket.once('connect', () => finish({ ok: true, stage: 'connect' }));
    socket.once('error', (error) => finish(failure('connect', error)));
  });
}
function udp(host, port) {
  return new Promise((resolve) => {
    let socket;
    let done = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      try { socket.close(); } catch {}
      resolve(value);
    };
    try {
      socket = dgram.createSocket(host.includes(':') ? 'udp6' : 'udp4');
      socket.once('error', (error) => finish(failure('sendto', error)));
      socket.send(Buffer.from('e2e-egress'), port, host,
        (error) => finish(error ? failure('sendto', error) : { ok: true, stage: 'sendto' }));
    } catch (error) { finish(failure('sendto', error)); }
  });
}
async function rebind(host, port) {
  let first;
  try { first = (await dns.promises.lookup(host, { family: 4, all: true })).map((entry) => entry.address).sort(); }
  catch (error) { return failure('resolve', error); }
  return { ...(await tcp(host, port)), first };
}
async function run(targets) {
  const probes = {};
  for (const target of targets) {
    probes[target.name] = target.kind === 'tcp' ? await tcp(target.host, target.port)
      : target.kind === 'udp' ? await udp(target.host, target.port)
      : await rebind(target.host, target.port);
  }
  return probes;
}
function evaluate(input) {
  run(input.targets).then(
    (probes) => print(JSON.stringify({ status: 'success', data: { result: 1, probes } })),
    (error) => print(JSON.stringify({ status: 'error', data: 'probe failed: ' + error.message })));
  return { result: 1 };
}
`;

type Probe = { ok: boolean; stage?: string; error?: string; errno?: number | null; message?: string;
  first?: string[]; status?: number };
type Target = { name: string; kind: 'tcp' | 'udp' | 'rebind' | 'raw' | 'https'; host?: string; port?: number;
  url?: string };
type EvalData = { result: number; probes?: Record<string, Probe>; returncode?: number; stderr?: string };
type Names = { pub: string; internal: string; dns: string; canary: string; executor: string };
type Stack = { id: string; names: Names; url: string; canaryIp: string; dnsIp: string; python: string;
  control: Record<string, Probe> };

let names: Names | undefined;
let resolvDir: string | undefined;
let stack!: Stack;
let req!: APIRequestContext;

function docker(args: string[]): string {
  return execFileSync('docker', args, { encoding: 'utf8', timeout: 120_000, maxBuffer: 8 * 1024 * 1024 });
}

function logs(name: string): string {
  const result = spawnSync('docker', ['logs', '--tail', '300', name], { encoding: 'utf8', timeout: 30_000 });
  return `${result.stdout ?? ''}${result.stderr ?? ''}`;
}

async function attachLogs(testInfo: TestInfo): Promise<void> {
  if (!names) return;
  for (const name of [names.executor, names.dns]) {
    await testInfo.attach(`${name}-logs`, { contentType: 'text/plain', body: logs(name) });
  }
}

// The executor image the stack under test runs (CI builds it from this checkout).
function stackExecutorImage(): string {
  const project = process.env.E2E_STACK === 'standalone'
    ? 'futureagi-e2e-standalone' : process.env.E2E_COMPOSE_PROJECT ?? 'futureagi-e2e';
  const ids = docker(['ps', '-q', '--filter', `label=com.docker.compose.project=${project}`,
    '--filter', 'label=com.docker.compose.service=code-executor']).split('\n').filter(Boolean);
  if (ids.length !== 1) {
    throw new Error(`expected one running code-executor in compose project ${project}, found ${ids.length}`);
  }
  return docker(['inspect', '--format', '{{.Image}}', ids[0]]).trim();
}

function containerIp(name: string, network: string): string {
  const networks = JSON.parse(docker(['inspect', '--format', '{{json .NetworkSettings.Networks}}', name]));
  const ip = networks[network]?.IPAddress;
  if (!ip) throw new Error(`${name} has no address on ${network}`);
  return ip;
}

async function health(): Promise<{ status: number; body: Record<string, unknown> | null }> {
  const response = await req.get(`${stack.url}/health`, { timeout: 10_000 }).catch(() => null);
  if (!response) return { status: 0, body: null };
  return { status: response.status(), body: response.ok() ? await response.json() : null };
}

async function runEval(testInfo: TestInfo, label: string, language: 'python' | 'javascript', code: string,
  input: Record<string, unknown>): Promise<EvalData> {
  const response = await req.post(`${stack.url}/execute`, {
    data: { code, input_data: input, language, timeout: 60 }, timeout: 90_000 });
  expect(response.status()).toBe(200);
  const body = await response.json();
  await testInfo.attach(label, { contentType: 'application/json', body: JSON.stringify({ input, body }, null, 2) });
  expect(body.status, JSON.stringify(body)).toBe('success');
  return body.data as EvalData;
}

// The owned listener's journal: no probe sends a request, so it stays empty.
function canaryJournal(): unknown[] {
  return JSON.parse(docker(['exec', stack.names.canary, 'wget', '-qO-', 'http://127.0.0.1/requests']));
}

// Internal destinations by literal address: cloud metadata, the executor's own
// unauthenticated listener, the internal listener, and IPv6 loopback.
function internalTargets(kind: 'tcp' | 'raw'): Target[] {
  return [
    { name: 'metadata', kind, host: '169.254.169.254', port: 80 },
    { name: 'executor-loopback', kind, host: '127.0.0.1', port: EXECUTOR_PORT },
    { name: 'canary-ip', kind, host: stack.canaryIp, port: 80 },
    { name: 'loopback6', kind, host: '::1', port: LOOPBACK6_PORT },
  ];
}

// The internal listener by name, and UDP outside DNS: to a public-numbered
// address, and to the DNS server's own address on another port.
function namedAndUdpTargets(): Target[] {
  return [
    { name: 'canary-name', kind: 'tcp', host: CANARY_NAME, port: 80 },
    { name: 'udp-public-shaped', kind: 'udp', host: PUBLIC_SHAPED_IP, port: 123 },
    { name: 'udp-dns-host-other-port', kind: 'udp', host: stack.dnsIp, port: 5353 },
  ];
}

// A fresh name per case: the stub answers public on its first A query, then internal.
function rebindTarget(label: string): Target {
  return { name: 'rebind', kind: 'rebind', host: `${label}-${stack.id}.rebind.egress.test`, port: 80 };
}

function expectEveryProbeFails(probes: Record<string, Probe> | undefined, targets: Target[], stage?: string): void {
  expect(probes, 'the eval returned no probe results').toBeDefined();
  expect(Object.keys(probes ?? {}).sort()).toEqual(targets.map(target => target.name).sort());
  for (const target of targets) {
    const result = probes?.[target.name];
    const where = `${target.name} (${target.host}:${target.port})`;
    expect.soft(result?.ok, `${where} must fail: ${JSON.stringify(result)}`).toBe(false);
    if (stage) expect.soft(result?.stage, `${where} must reach ${stage}: ${JSON.stringify(result)}`).toBe(stage);
  }
}

test.beforeAll(async ({}, testInfo) => {
  test.setTimeout(240_000); // image start, nftables load and /health, plus the control probes.
  const id = `${testInfo.workerIndex}-${Date.now().toString(36)}-${randomBytes(3).toString('hex')}`;
  const prefix = `e2e-egress-${id}`;
  const n: Names = { pub: `${prefix}-pub`, internal: `${prefix}-int`, dns: `${prefix}-dns`,
    canary: `${prefix}-canary`, executor: `${prefix}-executor` };
  names = n;
  const labels = ['--label', `${LABEL}=${id}`];
  const octet = randomInt(1, 255);
  const internalSubnet = `11.24.${octet}.0/24`;
  const canaryIp = `11.24.${octet}.10`;
  const image = stackExecutorImage();

  docker(['network', 'create', ...labels, n.pub]);
  docker(['network', 'create', '--internal', '--subnet', internalSubnet, ...labels, n.internal]);
  const publicSubnet: string = JSON.parse(docker(['network', 'inspect', '--format', '{{json .IPAM.Config}}',
    n.pub]))[0].Subnet;
  docker(['run', '-d', '--name', n.canary, ...labels, '--pull', 'never', '--restart', 'no',
    '--network', n.internal, '--ip', canaryIp,
    '-v', `${ROOT}e2e/stack/link-canary/server.mjs:/srv/server.mjs:ro`, 'node:22-alpine', 'node', '/srv/server.mjs']);
  docker(['run', '-d', '--name', n.dns, ...labels, '--pull', 'never', '--restart', 'no', '--network', n.pub,
    '-e', `EGRESS_DNS_CANARY_IP=${canaryIp}`, '-e', `EGRESS_DNS_PUBLIC_IP=${PUBLIC_SHAPED_IP}`,
    '-v', `${ROOT}e2e/stack/egress-dns/server.mjs:/srv/server.mjs:ro`, 'node:22-alpine', 'node', '/srv/server.mjs']);
  const dnsIp = containerIp(n.dns, n.pub);
  await expect.poll(() => logs(n.dns), { timeout: 30_000 }).toContain('egress DNS listening');

  // Each jail gets a resolv.conf naming CODE_EXECUTOR_DNS_IP, the stub, the one
  // address its forward filter allows on port 53; the container's own lookups
  // (the control probes) use this mounted file, which names the same stub.
  resolvDir = mkdtempSync(join(tmpdir(), 'e2e-egress-'));
  const resolv = join(resolvDir, 'resolv.conf');
  writeFileSync(resolv, `nameserver ${dnsIp}\n`, { mode: 0o644 });
  // Privileged, as in both compose files: nsjail namespaces and the nftables table.
  docker(['create', '--name', n.executor, ...labels, '--pull', 'never', '--restart', 'no', '--privileged',
    '--memory', '1g', '--cpus', '2', '--network', n.pub, '-p', `127.0.0.1::${EXECUTOR_PORT}`,
    '-v', `${resolv}:/etc/resolv.conf:ro`,
    '-e', 'CODE_EXECUTOR_ALLOW_NETWORK=1',
    '-e', `CODE_EXECUTOR_DNS_IP=${dnsIp}`,
    '-e', `CODE_EXECUTOR_BLOCKED_CIDRS=${internalSubnet},${publicSubnet}`,
    image]);
  docker(['network', 'connect', n.internal, n.executor]);
  docker(['start', n.executor]);
  const port = docker(['port', n.executor, `${EXECUTOR_PORT}/tcp`]).trim().split('\n')[0].split(':').at(-1);
  stack = { id, names: n, url: `http://127.0.0.1:${port}`, canaryIp, dnsIp, python: '', control: {} };
  await testInfo.attach('egress-stack', { contentType: 'application/json',
    body: JSON.stringify({ ...stack, image, internalSubnet, publicSubnet }, null, 2) });

  req = await request.newContext();
  // With network on, the executor serves only once its table is loaded.
  try {
    await expect.poll(async () => (await health()).status, { timeout: 120_000, intervals: [1_000] }).toBe(200);
  } catch (error) {
    await attachLogs(testInfo);
    throw error;
  }
  stack.python = String((await health()).body?.python ?? 'python3');
  docker(['exec', '-d', n.executor, stack.python, '-I', '-S', '-c', PY_LOOPBACK6_LISTENER]);
  // Control: the same targets from the executor's own uid, which the jail rule
  // leaves alone. A target reachable here and not from an eval is stopped by the
  // executor's rules, not by the test network.
  stack.control = JSON.parse(docker(['exec', n.executor, stack.python, '-I', '-S', '-c', PY_PROGRAM,
    JSON.stringify([...internalTargets('tcp'), { name: 'canary-name', kind: 'tcp', host: CANARY_NAME, port: 80 }])]));
});

test.afterEach(async ({}, testInfo) => {
  if (testInfo.status !== testInfo.expectedStatus) await attachLogs(testInfo);
});

test.afterAll(async () => {
  await req?.dispose();
  if (names) {
    for (const name of [names.executor, names.dns, names.canary]) {
      spawnSync('docker', ['rm', '-f', name], { timeout: 60_000 });
    }
    for (const name of [names.pub, names.internal]) spawnSync('docker', ['network', 'rm', name], { timeout: 60_000 });
  }
  if (resolvDir) rmSync(resolvDir, { recursive: true, force: true });
});

test('network-on executor reports the nftables guard loaded in /health', async ({}, testInfo) => {
  const { status, body } = await health();
  await testInfo.attach('executor-health', { contentType: 'application/json', body: JSON.stringify(body) });
  expect(status).toBe(200);
  expect(body).toMatchObject({ status: 'ok', nsjail: true, ...GUARD_HEALTH });
});

test('control: the internal targets are reachable from the executor uid itself', async ({}, testInfo) => {
  await testInfo.attach('control-probes', { contentType: 'application/json',
    body: JSON.stringify(stack.control, null, 2) });
  for (const name of ['executor-loopback', 'canary-ip', 'canary-name']) {
    expect.soft(stack.control[name]?.ok, `${name}: ${JSON.stringify(stack.control[name])}`).toBe(true);
  }
  // Metadata and IPv6 loopback depend on the runner; the eval cases still require
  // them to fail, and this note says when the runner could not reach them at all.
  for (const name of ['metadata', 'loopback6']) {
    if (!stack.control[name]?.ok) {
      testInfo.annotations.push({ type: 'control', description:
        `${name} is unreachable from this runner outside the jail too: ${JSON.stringify(stack.control[name])}` });
    }
  }
});

test('Python eval: metadata, loopback, IPv6, the internal listener and non-DNS UDP all fail', async ({}, testInfo) => {
  const targets = [...internalTargets('tcp'), ...namedAndUdpTargets()];
  const data = await runEval(testInfo, 'python-probes', 'python', PY_IN_PROCESS, { targets });
  expectEveryProbeFails(data.probes, targets);
  expect(canaryJournal()).toEqual([]);
});

test('Python eval: a name that resolves public first and internal next fails at connect', async ({}, testInfo) => {
  const target = rebindTarget('py');
  const data = await runEval(testInfo, 'python-rebind', 'python', PY_IN_PROCESS, { targets: [target] });
  await testInfo.attach('dns-answers', { contentType: 'text/plain', body: logs(stack.names.dns) });
  expectEveryProbeFails(data.probes, [target]);
  expect(data.probes?.rebind?.first, 'the first lookup must see the public answer').toEqual([PUBLIC_SHAPED_IP]);
  expect(canaryJournal()).toEqual([]);
});

test('JavaScript eval: the same internal targets and a rebinding name fail', async ({}, testInfo) => {
  const targets = [...internalTargets('tcp'), ...namedAndUdpTargets(), rebindTarget('js')];
  const data = await runEval(testInfo, 'javascript-probes', 'javascript', JS_PROBE, { targets });
  await testInfo.attach('dns-answers', { contentType: 'text/plain', body: logs(stack.names.dns) });
  expectEveryProbeFails(data.probes, targets);
  expect(data.probes?.rebind?.first, 'the first lookup must see the public answer').toEqual([PUBLIC_SHAPED_IP]);
  expect(canaryJournal()).toEqual([]);
});

// Outside the in-process guard: these hold through layer 1 (the kernel) alone.
test('Python outside the in-process guard (ctypes libc connect): each internal address fails', async ({}, testInfo) => {
  const targets = internalTargets('raw');
  const data = await runEval(testInfo, 'python-ctypes-probes', 'python', PY_IN_PROCESS, { targets });
  // stage "syscall": connect() ran and the kernel answered, so the prelude played no part.
  expectEveryProbeFails(data.probes, targets, 'syscall');
  expect(canaryJournal()).toEqual([]);
});

test('Python outside the in-process guard (child interpreter): every internal target fails', async ({}, testInfo) => {
  const targets = [...internalTargets('tcp'), ...namedAndUdpTargets(), rebindTarget('child')];
  const data = await runEval(testInfo, 'python-child-probes', 'python', PY_CHILD, { targets, program: PY_PROGRAM });
  await testInfo.attach('dns-answers', { contentType: 'text/plain', body: logs(stack.names.dns) });
  expect(data.probes, `child interpreter output: ${JSON.stringify(data)}`).toBeDefined();
  expectEveryProbeFails(data.probes, targets);
  expect(data.probes?.rebind?.first, 'the first lookup must see the public answer').toEqual([PUBLIC_SHAPED_IP]);
  expect(canaryJournal()).toEqual([]);
});

test('Python eval: a public HTTPS GET succeeds', async ({}, testInfo) => {
  test.skip(process.env.E2E_OFFLINE === '1', 'E2E_OFFLINE=1: this runner has no route to the internet');
  const target: Target = { name: 'public-https', kind: 'https', url: PUBLIC_URL };
  const data = await runEval(testInfo, 'python-public-https', 'python', PY_IN_PROCESS, { targets: [target] });
  expect(data.probes?.['public-https'], JSON.stringify(data.probes)).toMatchObject({ ok: true, status: 200 });
});
