import { test, expect } from '@playwright/test';
import { createHash } from 'node:crypto';
import { EeSandboxEngineReader, extractTarFile, compareIntact, EngineReadError, EngineBlocked, type DockerRun } from '../lib/ee-sandbox-engine-reader';
import * as engine from '../lib/ee-sandbox-engine-reader';

const sha = (bytes: Buffer | string) => `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
/** A one-file ustar archive, as `docker cp <c>:<path> -` writes it. */
function tar(name: string, content: Buffer): Buffer {
  const header = Buffer.alloc(512);
  header.write(name, 0, 'utf8');
  header.write('0000644\0', 100); header.write('0000000\0', 108); header.write('0000000\0', 116);
  header.write(content.length.toString(8).padStart(11, '0') + '\0', 124);
  header.write('00000000000\0', 136); header.write('        ', 148); header.write('0', 156); header.write('ustar\0', 257); header.write('00', 263);
  let sum = 0; for (const b of header) sum += b;
  header.write(sum.toString(8).padStart(6, '0') + '\0 ', 148);
  const pad = Buffer.alloc((512 - (content.length % 512)) % 512);
  return Buffer.concat([header, content, pad, Buffer.alloc(1024)]);
}
const CID = 'c0ffee'.padEnd(64, '0');
const WORKSPACE_MOUNT = { Type: 'volume', Name: 'vol-a', Source: '/var/lib/docker/volumes/vol-a/_data', Destination: '/workspace', RW: true };
function inspectJson(over: Record<string, unknown> = {}) {
  return JSON.stringify([{ Id: CID, Image: 'sha256:img1', State: { Running: true, StartedAt: '2026-11-21T10:00:00Z' },
    Config: { Labels: { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.id': 'sbx-1', 'omega.workspace-sandbox.tenant': 'tenant-a' } },
    Mounts: [{ Type: 'bind', Source: '/srv/cache', Destination: '/cache', RW: false }, WORKSPACE_MOUNT], ...over }]);
}
function fakeDocker(state: { ps?: string; inspect?: string; marker?: Buffer } = {}) {
  const argv: string[][] = [];
  const run: DockerRun = args => {
    argv.push(args);
    if (args[0] === 'ps') return state.ps ?? `${CID}\n`;
    if (args[0] === 'container' && args[1] === 'inspect') return state.inspect ?? inspectJson();
    if (args[0] === 'cp') return tar('marker.txt', state.marker ?? Buffer.from('marker-value'));
    throw new Error(`unexpected ${args.join(' ')}`);
  };
  return { run, argv };
}
const marker = 'marker.txt';
const path = `/workspace/${marker}`;

test('extractTarFile returns the bytes of the single file in a docker cp stream', () => {
  expect(extractTarFile(tar('marker.txt', Buffer.from('hello'))).toString()).toBe('hello');
  expect(extractTarFile(tar('big.bin', Buffer.alloc(1500, 7))).length).toBe(1500);
  expect(() => extractTarFile(Buffer.alloc(0))).toThrow(EngineReadError);
});

test('finds the container by both EE labels and reads inspect fields and the marker hash', () => {
  const { run, argv } = fakeDocker();
  const snap = new EeSandboxEngineReader(run).read('sbx-1', marker);
  expect(argv[0]).toEqual(['ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=omega.workspace-sandbox=1',
    '--filter', 'label=omega.workspace-sandbox.id=sbx-1']);
  expect(snap).toMatchObject({ containerId: CID, image: 'sha256:img1', running: true, startedAt: '2026-11-21T10:00:00Z',
    markerSha256: sha('marker-value') });
  expect(snap.tenantDigest).toMatch(/^sha256:[a-f0-9]{64}$/);
  expect(JSON.stringify(snap)).not.toContain('tenant-a');
});

test('refuses when zero or more than one container matches', () => {
  for (const ps of ['', `${CID}\n${'b'.repeat(64)}\n`]) {
    expect(() => new EeSandboxEngineReader(fakeDocker({ ps }).run).read('sbx-1', marker)).toThrow(EngineReadError);
  }
});

test('refuses a container whose labels do not name this sandbox', () => {
  const inspect = inspectJson({ Config: { Labels: { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.id': 'other' } } });
  expect(() => new EeSandboxEngineReader(fakeDocker({ inspect }).run).read('sbx-1', marker)).toThrow(EngineReadError);
});

test('only ps, container inspect and cp out of the container ever run: no exec, compose, write or rm', () => {
  const { run, argv } = fakeDocker();
  const reader = new EeSandboxEngineReader(run);
  reader.read('sbx-1', marker); reader.read('sbx-1', marker);
  for (const args of argv) {
    expect(['ps', 'container inspect', 'cp']).toContain(args[0] === 'container' ? `${args[0]} ${args[1]}` : args[0]);
    expect(args).not.toContain('exec');
    expect(args).not.toContain('compose');
    expect(args).not.toContain('rm');
    expect(args).not.toContain('run');
  }
  const cp = argv.find(args => args[0] === 'cp')!;
  expect(cp).toEqual(['cp', `${CID}:${path}`, '-']);
});

test('rejects a marker name that could break out of the sandbox workspace argument', () => {
  const reader = new EeSandboxEngineReader(fakeDocker().run);
  for (const bad of ['/workspace/marker.txt', '../etc/passwd', 'a/b.txt', 'a b;rm', '..', '.', '']) {
    expect(() => reader.read('sbx-1', bad), bad).toThrow(EngineReadError);
  }
  expect(() => reader.read('sbx;rm', marker)).toThrow(EngineReadError);
});

test('compareIntact: intact only when Id, Image, StartedAt, running, tenant and marker all match', () => {
  const base = new EeSandboxEngineReader(fakeDocker().run).read('sbx-1', marker);
  expect(compareIntact(base, base)).toEqual({ intact: true, differences: [] });
  const cases: Array<[string, Record<string, unknown>]> = [
    ['containerId', { Id: 'd'.repeat(64) }], ['image', { Image: 'sha256:img2' }],
    ['startedAt', { State: { Running: true, StartedAt: '2026-11-21T11:00:00Z' } }],
    ['running', { State: { Running: false, StartedAt: '2026-11-21T10:00:00Z' } }],
    ['tenant', { Config: { Labels: { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.id': 'sbx-1', 'omega.workspace-sandbox.tenant': 'tenant-b' } } }],
  ];
  for (const [name, over] of cases) {
    const now = new EeSandboxEngineReader(fakeDocker({ inspect: inspectJson(over), ps: `${(over.Id as string) ?? CID}\n` }).run).read('sbx-1', marker);
    const result = compareIntact(base, now);
    expect(result.intact, name).toBe(false);
    expect(result.differences, name).toContain(name);
  }
  const changed = new EeSandboxEngineReader(fakeDocker({ marker: Buffer.from('tampered') }).run).read('sbx-1', marker);
  expect(compareIntact(base, changed)).toEqual({ intact: false, differences: ['marker'] });
});

// ---- r2: served but absent is BLOCKED, the marker's directory comes from the engine, the ps argv is exact.

const blockedReason = (fn: () => unknown): string => {
  try { fn(); } catch (error) {
    expect(error, 'a BLOCKED engine read').toBeInstanceOf(engine.EngineBlocked);
    expect(String((error as Error).message)).toMatch(/^BLOCKED: /);
    return (error as { reason: string }).reason;
  }
  throw new Error('the read did not refuse');
};

test('r2 served but absent: zero or two matching containers is BLOCKED with a value-free reason', () => {
  const zero = blockedReason(() => new EeSandboxEngineReader(fakeDocker({ ps: '' }).run).read('sbx-1', marker));
  const two = blockedReason(() => new EeSandboxEngineReader(fakeDocker({ ps: `${CID}\n${'b'.repeat(64)}\n` }).run).read('sbx-1', marker));
  expect([zero, two]).toEqual(['NO_CONTAINER', 'AMBIGUOUS_CONTAINER']);
  for (const reason of [zero, two]) expect(reason).not.toContain('sbx-1');
});

test('r2 labels that do not re-check on inspect are BLOCKED', () => {
  const inspect = inspectJson({ Config: { Labels: { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.id': 'other' } } });
  expect(blockedReason(() => new EeSandboxEngineReader(fakeDocker({ inspect }).run).read('sbx-1', marker))).toBe('LABEL_MISMATCH');
});

test('r2 the marker path comes from the workspace mount in container inspect .Mounts', () => {
  const { run, argv } = fakeDocker();
  new EeSandboxEngineReader(run).read('sbx-1', marker);
  expect(argv.find(args => args[0] === 'cp')).toEqual(['cp', `${CID}:${WORKSPACE_MOUNT.Destination}/${marker}`, '-']);
  expect(engine.WORKSPACE_DESTINATION).toBe('/workspace');
});

test('r2 a missing or ambiguous workspace mount is BLOCKED and nothing is copied', () => {
  for (const [Mounts, reason] of [
    [[], 'NO_WORKSPACE_MOUNT'],
    [[{ Type: 'bind', Source: '/srv/cache', Destination: '/cache' }], 'NO_WORKSPACE_MOUNT'],
    [undefined, 'NO_WORKSPACE_MOUNT'],
    [[WORKSPACE_MOUNT, { ...WORKSPACE_MOUNT, Name: 'vol-b' }], 'AMBIGUOUS_WORKSPACE_MOUNT'],
  ] as const) {
    const { run, argv } = fakeDocker({ inspect: inspectJson({ Mounts }) });
    expect(blockedReason(() => new EeSandboxEngineReader(run).read('sbx-1', marker)), reason).toBe(reason);
    expect(argv.some(args => args[0] === 'cp'), reason).toBe(false);
  }
});

const PS = (id: string) => ['ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=omega.workspace-sandbox=1',
  '--filter', `label=omega.workspace-sandbox.id=${id}`];

test('r2 ALLOWED accepts ps only as the exact argv for a well-formed sandbox id', () => {
  const allowed = engine.allowedDockerArgs;
  expect(allowed(PS('sbx-1'))).toBe(true);
  expect(allowed(PS('sbx_0123456789abcdef01234567'))).toBe(true);
  const ps = PS('sbx-1');
  const refused: string[][] = [
    ['ps'], [...ps, '--filter', 'label=x=1'], [...ps, '--format', '{{.ID}}'], ps.slice(0, -1), ps.slice(0, -2), ps.slice(1),
    [ps[0], ps[2], ps[1], ...ps.slice(3)],
    [...ps.slice(0, 4), ps[6], ps[7], ps[4], ps[5]],
    ps.filter(arg => arg !== '--all'), ps.filter(arg => arg !== '--no-trunc'),
    ps.map(arg => (arg === '--quiet' ? '-q' : arg)),
    [...ps.slice(0, 5), 'label=omega.workspace-sandbox=0', ...ps.slice(6)],
    [...ps.slice(0, 7), 'label=omega.workspace-sandbox.tenant=sbx-1'],
  ];
  for (const args of refused) expect(allowed(args), args.join(' ')).toBe(false);
  for (const id of ['sbx/1', 'sbx,1', 'sbx 1', 'sbx=1', 'a=1,label=x', 'sbx.1', '', 'x'.repeat(129), 'sbx-1\n']) {
    expect(allowed(PS(id)), JSON.stringify(id)).toBe(false);
  }
});

test('r2 ALLOWED keeps container inspect <64-hex> and cp <64-hex>:<abs path> - exact, and nothing else', () => {
  const allowed = engine.allowedDockerArgs;
  expect(allowed(['container', 'inspect', CID])).toBe(true);
  expect(allowed(['cp', `${CID}:/workspace/marker.txt`, '-'])).toBe(true);
  for (const args of [
    ['container', 'inspect', CID.slice(0, 12)], ['container', 'inspect', CID.toUpperCase()], ['container', 'inspect', CID, '--size'],
    ['container', 'inspect', '--format', '{{.Id}}', CID], ['container', 'inspect', 'name-a'],
    ['cp', `${CID.slice(0, 12)}:/workspace/m`, '-'], ['cp', `${CID}:workspace/m`, '-'], ['cp', `${CID}:/workspace/../etc/passwd`, '-'],
    ['cp', `${CID}:/workspace/m`, '/tmp/out'], ['cp', '-a', `${CID}:/workspace/m`, '-'], ['cp', '-', `${CID}:/workspace/m`],
    ['exec', CID, 'cat', '/workspace/m'], ['run', 'img'], ['rm', CID], ['compose', 'ps'], ['container', 'rm', CID], [],
  ]) expect(allowed(args), args.join(' ')).toBe(false);
});

test('r2 the reader refuses a sandbox id outside the EE id pattern before any docker command', () => {
  for (const id of ['sbx.1', 'sbx/1', 'sbx,1', 'sbx 1', 'sbx=1']) {
    const { run, argv } = fakeDocker();
    expect(() => new EeSandboxEngineReader(run).read(id, marker), id).toThrow(/^sandbox engine read: bad sandbox id$/);
    expect(argv, id).toEqual([]);
  }
});

test('r2 a failing docker command is reported by verb only, never with its argv or stderr', () => {
  for (const verb of ['ps', 'container', 'cp']) {
    const { run } = fakeDocker();
    const failing: DockerRun = args => {
      if (args[0] === verb) throw new Error(`Command failed: docker ${args.join(' ')}\nError: No such object: ${CID}`);
      return run(args);
    };
    let message = '';
    try { new EeSandboxEngineReader(failing).read('sbx-1', marker); } catch (error) {
      expect(error, verb).toBeInstanceOf(EngineReadError);
      message = (error as Error).message;
    }
    expect(message, verb).toMatch(/^sandbox engine read: docker (ps|container inspect|cp) failed$/);
    for (const value of ['sbx-1', CID, marker]) expect(message, verb).not.toContain(value);
  }
});

// r5: a sandbox the warm pool started is CLAIMED, not labelled: Docker labels are immutable, so the container keeps
// the pool's neutral labels (sandbox=1, pool=1), has no id or tenant label, and is renamed to
// omega-wsbx-<tenant digest first 8>-<sandbox id sans non-alphanumerics, last 16>-<12 hex>.
const TENANT = 'a1b2c3d4e5f60718293a4b5c6d7e8f90';
const T8 = 'a1b2c3d4';
const SANDBOX = 'sbx_0123456789abcdef01234567';
const ID16 = SANDBOX.replace(/[^a-zA-Z0-9]/g, '').slice(-16);
const LAUNCH = '0123456789ab';
const claimedName = (t8 = T8, id16 = ID16, launch = LAUNCH) => `omega-wsbx-${t8}-${id16}-${launch}`;
const CLAIMED_PS = (t8 = T8, id16 = ID16) => ['ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=omega.workspace-sandbox=1',
  '--filter', 'label=omega.workspace-sandbox.pool=1', '--filter', `name=^/?omega-wsbx-${t8}-${id16}-[0-9a-f]{12}$`];
const LABEL_PS = (id: string) => ['ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=omega.workspace-sandbox=1',
  '--filter', `label=omega.workspace-sandbox.id=${id}`];
const POOL_LABELS = { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.pool': '1' };
function claimedInspect(over: Record<string, unknown> = {}) {
  return JSON.stringify([{ Id: CID, Name: `/${claimedName()}`, Image: 'sha256:img1',
    State: { Running: true, StartedAt: '2026-11-21T10:00:00Z' }, Config: { Labels: POOL_LABELS },
    Mounts: [WORKSPACE_MOUNT], ...over }]);
}
/** A docker where the id-label ps finds nothing and the claim-name ps answers `claimedPs`. */
function claimDocker(state: { labelPs?: string; claimedPs?: string; inspect?: string | (() => string); marker?: Buffer } = {}) {
  const argv: string[][] = [];
  const run: DockerRun = args => {
    argv.push(args);
    if (args[0] === 'ps') {
      return args.some(arg => arg.startsWith('label=omega.workspace-sandbox.pool=')) ? (state.claimedPs ?? `${CID}\n`) : (state.labelPs ?? '');
    }
    if (args[0] === 'container' && args[1] === 'inspect') {
      const inspect = state.inspect ?? claimedInspect();
      return typeof inspect === 'function' ? inspect() : inspect;
    }
    if (args[0] === 'cp') return tar('marker.txt', state.marker ?? Buffer.from('marker-value'));
    throw new Error(`unexpected ${args.join(' ')}`);
  };
  return { run, argv };
}
const psCalls = (argv: string[][]) => argv.filter(args => args[0] === 'ps');

test('r5 an id-label match is read as before and sends no claim-name ps', () => {
  const { run, argv } = fakeDocker({ ps: `${CID}\n`, inspect: inspectJson({ Config: { Labels: { 'omega.workspace-sandbox': '1',
    'omega.workspace-sandbox.id': SANDBOX, 'omega.workspace-sandbox.tenant': 'tenant-a' } } }) });
  const snap = new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT);
  expect(psCalls(argv)).toEqual([LABEL_PS(SANDBOX)]);
  expect(snap.containerId).toBe(CID);
});

test('r5 two id-label matches stay BLOCKED and send no claim-name ps', () => {
  const { run, argv } = fakeDocker({ ps: `${CID}\n${'b'.repeat(64)}\n` });
  expect(blockedReason(() => new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT))).toBe('AMBIGUOUS_CONTAINER');
  expect(psCalls(argv)).toEqual([LABEL_PS(SANDBOX)]);
});

test('r5 no id-label match and one claimed container by name: found, marker read, the exact second ps sent', () => {
  const { run, argv } = claimDocker();
  const snap = new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT);
  expect(psCalls(argv)).toEqual([LABEL_PS(SANDBOX), CLAIMED_PS()]);
  expect(snap).toMatchObject({ containerId: CID, image: 'sha256:img1', running: true, startedAt: '2026-11-21T10:00:00Z',
    markerSha256: sha('marker-value') });
  expect(argv.find(args => args[0] === 'cp')).toEqual(['cp', `${CID}:${path}`, '-']);
});

test('r5 a claimed container is intact across reads and a changed marker is a difference', () => {
  const reader = new EeSandboxEngineReader(claimDocker().run);
  const baseline = reader.read(SANDBOX, marker, TENANT);
  expect(compareIntact(baseline, reader.read(SANDBOX, marker, TENANT))).toEqual({ intact: true, differences: [] });
  const changed = new EeSandboxEngineReader(claimDocker({ marker: Buffer.from('other') }).run).read(SANDBOX, marker, TENANT);
  expect(compareIntact(baseline, changed).differences).toEqual(['marker']);
});

test('r5 a claimed container whose Name changes between reads is not intact', () => {
  let name = claimedName();
  const { run } = claimDocker({ inspect: () => claimedInspect({ Name: `/${name}` }) });
  const reader = new EeSandboxEngineReader(run);
  const baseline = reader.read(SANDBOX, marker, TENANT);
  name = claimedName(T8, ID16, 'ba9876543210');
  const result = compareIntact(baseline, reader.read(SANDBOX, marker, TENANT));
  expect(result.intact).toBe(false);
  expect(result.differences).toContain('name');
});

test('r5 a claimed container named for another tenant or sandbox is BLOCKED', () => {
  for (const name of [claimedName('ffffffff'), claimedName(T8, 'othersandbox0001'), claimedName(T8, ID16, 'ZZZZZZZZZZZZ'),
    claimedName(T8, ID16, '0123456789abc'), `x${claimedName()}`, `${claimedName()}x`, claimedName(T8, ID16, '')]) {
    const { run } = claimDocker({ inspect: claimedInspect({ Name: `/${name}` }) });
    expect(blockedReason(() => new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT)), name).toBe('LABEL_MISMATCH');
  }
});

test('r5 a claimed container that carries an id or tenant label, or lacks the pool label, is BLOCKED', () => {
  for (const labels of [
    { ...POOL_LABELS, 'omega.workspace-sandbox.id': SANDBOX }, { ...POOL_LABELS, 'omega.workspace-sandbox.tenant': 'tenant-a' },
    { 'omega.workspace-sandbox': '1' }, { ...POOL_LABELS, 'omega.workspace-sandbox.pool': '0' }, { 'omega.workspace-sandbox.pool': '1' },
  ]) {
    const { run } = claimDocker({ inspect: claimedInspect({ Config: { Labels: labels } }) });
    expect(blockedReason(() => new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT)), JSON.stringify(labels)).toBe('LABEL_MISMATCH');
  }
});

test('r5 no label match and no or several claimed matches is BLOCKED', () => {
  expect(blockedReason(() => new EeSandboxEngineReader(claimDocker({ claimedPs: '' }).run).read(SANDBOX, marker, TENANT))).toBe('NO_CONTAINER');
  expect(blockedReason(() => new EeSandboxEngineReader(claimDocker({ claimedPs: `${CID}\n${'b'.repeat(64)}\n` }).run)
    .read(SANDBOX, marker, TENANT))).toBe('AMBIGUOUS_CONTAINER');
});

test('r5 without A tenant digest no claim-name ps is sent and the read is BLOCKED', () => {
  const { run, argv } = claimDocker();
  expect(blockedReason(() => new EeSandboxEngineReader(run).read(SANDBOX, marker))).toBe('NO_CONTAINER');
  expect(psCalls(argv)).toEqual([LABEL_PS(SANDBOX)]);
});

test('r5 a malformed tenant digest is refused before any docker command', () => {
  for (const bad of ['', 'xyz', 'A1B2C3D4E5', 'a1b2c3d', 'a1b2c3d4/..']) {
    const { run, argv } = claimDocker();
    expect(() => new EeSandboxEngineReader(run).read(SANDBOX, marker, bad), bad).toThrow(EngineReadError);
    expect(argv, bad).toEqual([]);
  }
});

test('r5 ALLOWED accepts the claim-name ps only in its exact form', () => {
  const allowed = engine.allowedDockerArgs;
  expect(allowed(CLAIMED_PS())).toBe(true);
  expect(allowed(CLAIMED_PS('00000000', 'sbx1'))).toBe(true);
  const ps = CLAIMED_PS();
  const refused: string[][] = [
    [...ps, '--filter', 'label=x=1'], ps.slice(0, -1), ps.slice(1), [ps[0], ps[2], ps[1], ...ps.slice(3)],
    [...ps.slice(0, 5), ps[7], ps[8], ps[5], ps[6]], [...ps.slice(0, 5), ps[7], ps[8], ps[5], ps[6]].reverse(),
    ps.filter(arg => arg !== '--all'), ps.map(arg => (arg === '--quiet' ? '-q' : arg)),
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${ID16}-[0-9a-f]{12}`],
    [...ps.slice(0, 8), `name=omega-wsbx-${T8}-${ID16}-[0-9a-f]{12}$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${ID16}-.*$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${ID16}-[0-9a-f]{12}$|^/?x$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${ID16}-[0-9a-f]{12}$\n`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${ID16}-[0-9a-f]{12}$,label=x`],
    [...ps.slice(0, 8), 'name=^/?omega-wsbx-ffffff-x-[0-9a-f]{12}$'],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8.toUpperCase()}-${ID16}-[0-9a-f]{12}$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}9-${ID16}-[0-9a-f]{12}$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${ID16}x_-[0-9a-f]{12}$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}-${'a'.repeat(17)}-[0-9a-f]{12}$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-${T8}--[0-9a-f]{12}$`],
    [...ps.slice(0, 7), 'label=omega.workspace-sandbox.pool=0', ps[8]],
    [...ps.slice(0, 5), 'label=omega.workspace-sandbox.id=sbx-1', ps[6], ps[7], ps[8]],
  ];
  for (const args of refused) expect(allowed(args), args.join(' ')).toBe(false);
});

test('r5 the id-label ps stays allowed exactly as before', () => {
  expect(engine.allowedDockerArgs(LABEL_PS(SANDBOX))).toBe(true);
  expect(engine.allowedDockerArgs([...LABEL_PS(SANDBOX), 'label=omega.workspace-sandbox.pool=1'])).toBe(false);
});

test('r5 claimed evidence and failures are value-free', () => {
  const { run } = claimDocker();
  const snap = new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT);
  const text = JSON.stringify(snap);
  for (const value of [claimedName(), T8, ID16, LAUNCH, TENANT, 'omega-wsbx']) expect(text, value).not.toContain(value);
  for (const [claimedPs, inspect] of [['', undefined], [`${CID}\n${'b'.repeat(64)}\n`, undefined],
    [undefined, claimedInspect({ Name: '/omega-wsbx-ffffffff-zzzz-000000000000' })]] as Array<[string | undefined, string | undefined]>) {
    let message = '';
    try { new EeSandboxEngineReader(claimDocker({ claimedPs, inspect }).run).read(SANDBOX, marker, TENANT); } catch (error) { message = (error as Error).message; }
    expect(message).toMatch(/^BLOCKED: [A-Z_]+$/);
    for (const value of [T8, ID16, TENANT, CID, 'omega-wsbx']) expect(message).not.toContain(value);
  }
  const failing: DockerRun = args => { if (args[0] === 'ps' && args.some(arg => arg.includes('pool'))) throw new Error(`boom ${args.join(' ')}`); return run(args); };
  let message = '';
  try { new EeSandboxEngineReader(failing).read(SANDBOX, marker, TENANT); } catch (error) { message = (error as Error).message; }
  expect(message).toBe('sandbox engine read: docker ps failed');
});

// r6: when the claim-name ps with A's tenant prefix finds nothing, ONE diagnostic ps with the prefix left as the
// literal [0-9a-f]{8} tells a container claimed under another tenant prefix (BLOCKED L7_TENANT_DIGEST_MISMATCH)
// from no container at all (NO_CONTAINER). The container it finds is never inspected or copied from.
const DIAG_PS = (id16 = ID16) => ['ps', '--all', '--quiet', '--no-trunc', '--filter', 'label=omega.workspace-sandbox=1',
  '--filter', 'label=omega.workspace-sandbox.pool=1', '--filter', `name=^/?omega-wsbx-[0-9a-f]{8}-${id16}-[0-9a-f]{12}$`];
const isDiag = (args: string[]) => args[args.length - 1].startsWith('name=^/?omega-wsbx-[0-9a-f]{8}-');
/** No id-label match; the claim-name ps (A's t8) answers `claimedPs`, the diagnostic ps answers `diagPs`. */
function diagDocker(state: { claimedPs?: string; diagPs?: string } = {}) {
  const argv: string[][] = [];
  const run: DockerRun = args => {
    argv.push(args);
    if (args[0] === 'ps') {
      if (isDiag(args)) return state.diagPs ?? '';
      return args.some(arg => arg.startsWith('label=omega.workspace-sandbox.pool=')) ? (state.claimedPs ?? '') : '';
    }
    if (args[0] === 'container' && args[1] === 'inspect') return claimedInspect();
    if (args[0] === 'cp') return tar('marker.txt', Buffer.from('marker-value'));
    throw new Error(`unexpected ${args.join(' ')}`);
  };
  return { run, argv };
}
const OTHER = 'd'.repeat(64);

test('r6 zero with A t8 and one under another t8 is BLOCKED L7_TENANT_DIGEST_MISMATCH, nothing inspected or copied', () => {
  const { run, argv } = diagDocker({ diagPs: `${OTHER}\n` });
  expect(blockedReason(() => new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT))).toBe('L7_TENANT_DIGEST_MISMATCH');
  expect(psCalls(argv)).toEqual([LABEL_PS(SANDBOX), CLAIMED_PS(), DIAG_PS()]);
  expect(argv.filter(args => args[0] !== 'ps')).toEqual([]);
});

test('r6 zero with A t8 and zero or two under any t8 stays BLOCKED NO_CONTAINER, nothing inspected or copied', () => {
  for (const diagPs of ['', `${OTHER}\n${'e'.repeat(64)}\n`]) {
    const { run, argv } = diagDocker({ diagPs });
    expect(blockedReason(() => new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT)), JSON.stringify(diagPs)).toBe('NO_CONTAINER');
    expect(psCalls(argv)).toEqual([LABEL_PS(SANDBOX), CLAIMED_PS(), DIAG_PS()]);
    expect(argv.filter(args => args[0] !== 'ps')).toEqual([]);
  }
});

test('r6 the diagnostic ps is sent only when the claim-name ps with A t8 finds nothing', () => {
  const found = diagDocker({ claimedPs: `${CID}\n`, diagPs: `${OTHER}\n` });
  new EeSandboxEngineReader(found.run).read(SANDBOX, marker, TENANT);
  expect(psCalls(found.argv)).toEqual([LABEL_PS(SANDBOX), CLAIMED_PS()]);
  const two = diagDocker({ claimedPs: `${CID}\n${OTHER}\n`, diagPs: `${OTHER}\n` });
  expect(blockedReason(() => new EeSandboxEngineReader(two.run).read(SANDBOX, marker, TENANT))).toBe('AMBIGUOUS_CONTAINER');
  expect(psCalls(two.argv)).toEqual([LABEL_PS(SANDBOX), CLAIMED_PS()]);
  const noDigest = diagDocker({ diagPs: `${OTHER}\n` });
  expect(blockedReason(() => new EeSandboxEngineReader(noDigest.run).read(SANDBOX, marker))).toBe('NO_CONTAINER');
  expect(psCalls(noDigest.argv)).toEqual([LABEL_PS(SANDBOX)]);
});

test('r6 ALLOWED accepts the diagnostic ps only in its exact form', () => {
  const allowed = engine.allowedDockerArgs;
  expect(allowed(DIAG_PS())).toBe(true);
  expect(allowed(DIAG_PS('sbx1'))).toBe(true);
  const ps = DIAG_PS();
  const name = (prefix: string, id16 = ID16) => [...ps.slice(0, 8), `name=^/?omega-wsbx-${prefix}-${id16}-[0-9a-f]{12}$`];
  const refused: string[][] = [
    // a pattern or a non-hex concrete value in place of the literal [0-9a-f]{8}
    name('[0-9a-f]{7}'), name('[0-9a-f]{9}'), name('[0-9a-f]{1,8}'), name('[0-9a-f]+'), name('[0-9A-F]{8}'), name('[a-f0-9]{8}'),
    name('.{8}'), name('.*'), name('[^-]{8}'), name('[0-9a-f]{8}|.*'), name('ZZZZZZZZ'), name(T8.toUpperCase()), name(''),
    // other ids
    name('[0-9a-f]{8}', `${ID16}x_`), name('[0-9a-f]{8}', 'a'.repeat(17)), name('[0-9a-f]{8}', ''), name('[0-9a-f]{8}', '.*'),
    name('[0-9a-f]{8}', '[0-9a-z]{16}'),
    // extra, missing, reordered or altered args
    [...ps, '--filter', 'label=x=1'], ps.slice(0, -1), ps.slice(1), [ps[0], ps[2], ps[1], ...ps.slice(3)],
    [...ps.slice(0, 5), ps[7], ps[8], ps[5], ps[6]], ps.filter(arg => arg !== '--all'), ps.map(arg => (arg === '--quiet' ? '-q' : arg)),
    [...ps.slice(0, 7), 'label=omega.workspace-sandbox.pool=0', ps[8]], [...ps.slice(0, 5), ps[7], ps[8]],
    [...ps.slice(0, 8), `${ps[8]}\n`], [...ps.slice(0, 8), `${ps[8]},label=x`], [...ps.slice(0, 8), `${ps[8]}|^/?x$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-[0-9a-f]{8}-${ID16}-.*$`], [...ps.slice(0, 8), `name=omega-wsbx-[0-9a-f]{8}-${ID16}-[0-9a-f]{12}$`],
    [...ps.slice(0, 8), `name=^/?omega-wsbx-[0-9a-f]{8}-${ID16}-[0-9a-f]{12}`],
  ];
  for (const args of refused) expect(allowed(args), args.join(' ')).toBe(false);
  // r5 forms stay exactly as they were
  expect(allowed(CLAIMED_PS())).toBe(true);
  expect(allowed(LABEL_PS(SANDBOX))).toBe(true);
});

test('r6 the mismatch reason is value-free: the fixed code only, no digest, prefix, name or id', () => {
  const { run } = diagDocker({ diagPs: `${OTHER}\n` });
  let error: unknown;
  try { new EeSandboxEngineReader(run).read(SANDBOX, marker, TENANT); } catch (caught) { error = caught; }
  const message = (error as Error).message;
  expect(message).toBe('BLOCKED: L7_TENANT_DIGEST_MISMATCH');
  expect(message.replace('L7_TENANT_DIGEST_MISMATCH', '')).not.toMatch(/[0-9a-f]{2,}/);
  for (const value of [T8, ID16, TENANT, OTHER, CID, 'omega-wsbx', SANDBOX]) expect(message).not.toContain(value);
  expect(JSON.stringify(error)).not.toMatch(/[0-9a-f]{8}/);
});
