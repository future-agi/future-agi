import { test, expect } from '@playwright/test';
import { readFileSync } from 'node:fs';
import { runL7Present } from '../lib/ee-sandbox-l7';
import * as l7 from '../lib/ee-sandbox-l7';
import { SANDBOX_ROOT, type SandboxSend } from '../lib/ee-sandbox-actors';
import type { DockerRun } from '../lib/ee-sandbox-engine-reader';
import { rigOnlyJourneyAdmission, type RigOnlyAdmission, type RigOnlyEntry } from '../flows/journeys/publication-contract';
import { createHash } from 'node:crypto';
import { mkdtempSync, writeFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const CID = 'ab'.repeat(32);
// A's scope (synthetic ids): the L7 leg computes A's EE tenant digest from them.
const OWNER_A = { n: 'A', organizationId: 'org-fixture-a', workspaceId: 'ws-fixture-a' };
function tar(content: string): Buffer {
  const header = Buffer.alloc(512);
  header.write('m.txt', 0); header.write(Buffer.byteLength(content).toString(8).padStart(11, '0') + '\0', 124);
  return Buffer.concat([header, Buffer.from(content), Buffer.alloc(512), Buffer.alloc(1024)]);
}
const caps = { defaultImage: 'img', idleTtlSeconds: { default: 60 } };
const MOUNTS = [{ Type: 'volume', Name: 'vol-a', Source: '/var/lib/docker/volumes/vol-a/_data', Destination: '/workspace', RW: true }];
function world(opts: { tamperAfter?: number; foreignStatus?: number; ps?: (call: number) => string; mounts?: unknown; inspectFailsAfter?: number }) {
  let inspectCalls = 0;
  let psCalls = 0;
  let markerValue = '';
  let docker = 0;
  const log: string[] = [];
  const send: SandboxSend = async (actor, method, path, data) => {
    const who = (actor as { n: string }).n;
    log.push(`${who} ${method} ${path.replace(SANDBOX_ROOT, '')}`);
    if (who === 'A') {
      if (method === 'GET' && path === SANDBOX_ROOT) return { status: 200, body: { caps } };
      if (method === 'POST') return { status: 201, body: { sandbox: { id: 'sbx-1' } } };
      if (method === 'GET') return { status: 200, body: { sandbox: { status: 'active' } } };
      if (method === 'PUT') { markerValue = (data as { content: string }).content; return { status: 200, body: {} }; }
      return { status: 200, body: {} };
    }
    return method === 'GET' && path === SANDBOX_ROOT ? { status: 200, body: { sandboxes: [] } } : { status: opts.foreignStatus ?? 404, body: {} };
  };
  const run: DockerRun = args => {
    if (args[0] === 'ps') return opts.ps ? opts.ps(++psCalls) : `${CID}\n`;
    if (args[0] === 'container' && opts.inspectFailsAfter !== undefined && ++inspectCalls > opts.inspectFailsAfter) {
      throw new Error(`Command failed: docker ${args.join(' ')}`);
    }
    if (args[0] === 'container') return JSON.stringify([{ Id: CID, Image: 'i', State: { Running: true, StartedAt: 't' },
      Config: { Labels: { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.id': 'sbx-1', 'omega.workspace-sandbox.tenant': 't1' } },
      Mounts: 'mounts' in opts ? opts.mounts : MOUNTS }]);
    docker++;
    return tar(opts.tamperAfter !== undefined && docker > opts.tamperAfter ? 'tampered' : markerValue);
  };
  return { send, run, log };
}
async function go(opts: Parameters<typeof world>[0]) {
  const w = world(opts);
  const failures: string[] = [];
  const attached: string[] = [];
  const result = await runL7Present({ send: w.send, docker: w.run, owner: OWNER_A, suffix: 's',
    foreign: [{ label: 'ownerB', actor: { n: 'B' } }, { label: 'memberB0', actor: { n: 'M' } }],
    softTrue: (c, m) => { if (!c) failures.push(m); }, attach: async (_n, body) => { attached.push(body); } });
  return { result, failures, attached, log: w.log };
}

test('all refused and intact: passes, each foreign attempt followed by an engine read, cleanup as A last', async () => {
  const { result, failures, attached, log } = await go({});
  expect(failures).toEqual([]);
  expect(result).toEqual({ refused: true, intact: true });
  expect(JSON.parse(attached[0]).engineReads).toHaveLength(8);
  expect(log[log.length - 1]).toBe('A DELETE /sbx-1');
  expect(attached[0]).not.toContain('sbx-1');
});

test('a 200 on a foreign verb fails the leg', async () => {
  const { failures, result } = await go({ foreignStatus: 200 });
  expect(result.refused).toBe(false);
  expect(failures.some(f => f.includes('403/404'))).toBe(true);
});

test('a marker that changes after an attempt fails the leg and names the difference', async () => {
  const { failures, result } = await go({ tamperAfter: 3 });
  expect(result.intact).toBe(false);
  expect(failures.some(f => f.includes('intact') && f.includes('marker'))).toBe(true);
});

// ---- r2: the branch opens only through the spec's applies_when evaluator; served but absent is BLOCKED.

const EXPRESSION = 'served:ee-sandbox-engine & env:selfhost-rig';
type Evaluate = (expression: string) => Promise<{ branch: 'capability' | 'absence' }>;
function evaluator(answer: 'capability' | 'absence' | 'throw') {
  const calls: string[] = [];
  const evaluate: Evaluate = async expression => {
    calls.push(expression);
    if (answer === 'throw') throw new Error('APPLICABILITY_EVIDENCE_MISSING');
    return { branch: answer };
  };
  return { evaluate, calls };
}
const L7_SPEC = 'flows/journeys/two-tenant-isolation.spec.ts';
type Admission = () => RigOnlyAdmission;
const entry = (file: string): RigOnlyEntry => ({ file, line: 1, title: 'JRN-E2E-003.L7: Sandboxes' });
function admission(result: RigOnlyAdmission) {
  const calls: number[] = [];
  const fn: Admission = () => { calls.push(1); return result; };
  return { fn, calls };
}
const ADMITTED: Admission = () => ({ admitted: true, entries: [entry(L7_SPEC)] });
const NOT_REQUESTED: Admission = () => ({ admitted: false, reason: 'RIG_ONLY_NOT_REQUESTED' });
async function withEnv<T>(values: Record<string, string>, fn: () => Promise<T>): Promise<T> {
  const saved = Object.fromEntries(Object.keys(values).map(key => [key, process.env[key]]));
  Object.assign(process.env, values);
  try { return await fn(); } finally {
    for (const [key, value] of Object.entries(saved)) if (value === undefined) delete process.env[key]; else process.env[key] = value;
  }
}

test('r2 E2E_L7_ENGINE_RIG=1 does not open the present branch', async () => {
  await withEnv({ E2E_L7_ENGINE_RIG: '1', E2E_L7_WORKSPACE_DIR: '/workspace' }, async () => {
    for (const answer of ['absence', 'throw'] as const) {
      const gate = await l7.l7PresentApplies(EXPRESSION, evaluator(answer).evaluate);
      expect(gate.present, answer).toBe(false);
    }
  });
  expect(Object.keys(l7)).not.toContain('l7RigRequested');
  for (const file of ['lib/ee-sandbox-l7.ts', 'lib/ee-sandbox-engine-reader.ts', 'lib/ee-sandbox-actors.ts',
    'flows/journeys/two-tenant-isolation.spec.ts']) {
    const text = readFileSync(new URL(`../${file}`, import.meta.url), 'utf8');
    expect(text, file).not.toMatch(/E2E_L7_ENGINE_RIG|E2E_L7_WORKSPACE_DIR|l7RigRequested/);
  }
  const libs = ['lib/ee-sandbox-l7.ts', 'lib/ee-sandbox-actors.ts']
    .map(file => readFileSync(new URL(`../${file}`, import.meta.url), 'utf8')).join('\n');
  expect(libs, 'no env read in the L7 modules').not.toContain('process.env');
});

test('r2 the branch opens only when the evaluator says capability for the exact served & selfhost-rig expression', async () => {
  // r3: the env term is answered by the rig-only admission (an admitted fake here), the evaluator gets the rest.
  const yes = evaluator('capability');
  expect(await l7.l7PresentApplies(EXPRESSION, yes.evaluate, ADMITTED)).toEqual({ present: true, reason: null });
  expect(yes.calls).toEqual(['served:ee-sandbox-engine']);
  expect(l7.L7_APPLIES_WHEN).toBe(EXPRESSION);
  const no = await l7.l7PresentApplies(EXPRESSION, evaluator('absence').evaluate, ADMITTED);
  expect(no).toEqual({ present: false, reason: 'ABSENCE' });
  const unevaluable = await l7.l7PresentApplies(EXPRESSION, evaluator('throw').evaluate, NOT_REQUESTED);
  expect(unevaluable).toEqual({ present: false, reason: 'APPLICABILITY_UNEVALUABLE' });
  for (const other of ['served:ee-sandbox-engine', 'env:selfhost-rig', 'always', `${EXPRESSION} & served:x`]) {
    const spy = evaluator('capability');
    expect((await l7.l7PresentApplies(other, spy.evaluate, ADMITTED)).present, other).toBe(false);
    expect(spy.calls, other).toEqual([]);
  }
});

test('r2 the spec opens L7 through l7PresentApplies(leg.applies_when, coreApplicability) and nothing else', () => {
  const spec = readFileSync(new URL('../flows/journeys/two-tenant-isolation.spec.ts', import.meta.url), 'utf8');
  expect(spec).toContain("leg.id === 'L7' && (await l7PresentApplies(leg.applies_when, coreApplicability)).present");
  expect(spec).toMatch(/import \{[^}]*\bcoreApplicability\b[^}]*\} from '\.\/console-core-seams'/);
});

async function blocked(opts: Parameters<typeof world>[0]) {
  const w = world(opts);
  const failures: string[] = [];
  let error: unknown;
  try {
    await runL7Present({ send: w.send, docker: w.run, owner: OWNER_A, suffix: 's',
      foreign: [{ label: 'ownerB', actor: { n: 'B' } }],
      softTrue: (c, m) => { if (!c) failures.push(m); }, attach: async () => {} });
  } catch (caught) { error = caught; }
  return { error: error as Error | undefined, failures, log: w.log };
}

test('r2 served but zero matching containers fails the leg BLOCKED (never skipped, never passed), cleanup as A', async () => {
  const { error, log } = await blocked({ ps: () => '' });
  expect(error, 'the leg fails').toBeInstanceOf(Error);
  expect(error!.message).toBe('BLOCKED: L7 sandbox engine NO_CONTAINER');
  expect(log.some(line => line.startsWith('B '))).toBe(false);
  expect(log[log.length - 1]).toBe('A DELETE /sbx-1');
});

test('r2 served but two matching containers fails the leg BLOCKED', async () => {
  const { error } = await blocked({ ps: () => `${CID}\n${'cd'.repeat(32)}\n` });
  expect(error?.message).toBe('BLOCKED: L7 sandbox engine AMBIGUOUS_CONTAINER');
  expect(error?.message).not.toContain(CID);
});

test('r2 a missing workspace mount fails the leg BLOCKED', async () => {
  const { error } = await blocked({ mounts: [] });
  expect(error?.message).toBe('BLOCKED: L7 sandbox engine NO_WORKSPACE_MOUNT');
});

test('r2 a container that disappears after a foreign attempt is not intact, and says why', async () => {
  const { error, failures } = await blocked({ ps: call => (call === 1 ? `${CID}\n` : '') });
  expect(error).toBeUndefined();
  expect(failures.some(f => f.includes('intact') && f.includes('engine:NO_CONTAINER'))).toBe(true);
});

test('r2 a docker read that fails after a foreign attempt is not intact, value-free, and the evidence is still attached', async () => {
  const { error, failures } = await blocked({ inspectFailsAfter: 1 });
  expect(error).toBeUndefined();
  expect(failures.some(f => f.includes('intact') && f.includes('engine:READ_FAILED'))).toBe(true);
  expect(failures.join('\n')).not.toContain(CID);
});

// ---- r3: env:selfhost-rig is answered at the leg from the rig-only admission; admitted + unevaluable is BLOCKED.

test('r3 env:selfhost-rig is TRUE only when the rig-only admission is admitted and lists the two-tenant spec', async () => {
  expect(l7.L7_SPEC_FILE).toBe(L7_SPEC);
  expect(l7.selfhostRigAdmitted(ADMITTED)).toBe(true);
  expect(l7.selfhostRigAdmitted(NOT_REQUESTED)).toBe(false);
  expect(l7.selfhostRigAdmitted(() => ({ admitted: true, entries: [entry('flows/journeys/console-admin-controls.spec.ts')] }))).toBe(false);
  expect(l7.selfhostRigAdmitted(() => ({ admitted: false, reason: 'RIG_ONLY_REFUSED_UNDER_CI:CI' }))).toBe(false);
  for (const [fake, want] of [[ADMITTED, true], [NOT_REQUESTED, false]] as const) {
    const result = await l7.evaluateLegApplicability('env:selfhost-rig & served:ee-sandbox-engine', evaluator('capability').evaluate, fake);
    expect(result, String(want)).toEqual({ admitted: want, outcome: want ? 'capability' : 'absence' });
  }
});

test('r3 an unknown env term is UNEVALUABLE, whatever the admission and the evaluator say', async () => {
  for (const fake of [ADMITTED, NOT_REQUESTED]) {
    for (const answer of ['capability', 'absence'] as const) {
      const spy = evaluator(answer);
      const result = await l7.evaluateLegApplicability('served:ee-sandbox-engine & env:other', spy.evaluate, fake);
      expect(result.outcome, answer).toBe('unevaluable');
    }
  }
  const alone = await l7.evaluateLegApplicability('env:selfhost-rig & env:other', evaluator('capability').evaluate, ADMITTED);
  expect(alone).toEqual({ admitted: true, outcome: 'unevaluable', cause: 'unknown_env_term' });
});

test('r3 the non-env terms reach the evaluator as their own conjunction, without the env term', async () => {
  const spy = evaluator('capability');
  await l7.l7PresentApplies(EXPRESSION, spy.evaluate, ADMITTED);
  expect(spy.calls).toEqual(['served:ee-sandbox-engine']);
  const many = evaluator('capability');
  await l7.evaluateLegApplicability('served:ee-sandbox-engine & env:selfhost-rig & admitted:x', many.evaluate, NOT_REQUESTED);
  expect(many.calls).toEqual(['served:ee-sandbox-engine & admitted:x']);
  for (const call of [...spy.calls, ...many.calls]) expect(call).not.toContain('env:');
});

test('r3 present only when env:selfhost-rig is TRUE AND the evaluator answers capability', async () => {
  expect(await l7.l7PresentApplies(EXPRESSION, evaluator('capability').evaluate, ADMITTED)).toEqual({ present: true, reason: null });
  expect(await l7.l7PresentApplies(EXPRESSION, evaluator('capability').evaluate, NOT_REQUESTED))
    .toEqual({ present: false, reason: 'ABSENCE' });
  expect(await l7.l7PresentApplies(EXPRESSION, evaluator('absence').evaluate, ADMITTED)).toEqual({ present: false, reason: 'ABSENCE' });
  expect(await l7.l7PresentApplies(EXPRESSION, evaluator('absence').evaluate, NOT_REQUESTED))
    .toEqual({ present: false, reason: 'ABSENCE' });
});

test('r3 admitted rig run + unevaluable applies_when fails the leg BLOCKED, value-free, never absent or skipped', async () => {
  const leak = 'sbx-secret-value /srv/private';
  const evaluate: Evaluate = async () => { throw new Error(leak); };
  let error: unknown;
  let result: unknown;
  try { result = await l7.l7PresentApplies(EXPRESSION, evaluate, ADMITTED); } catch (caught) { error = caught; }
  expect(result, 'no absent/skip answer is returned').toBeUndefined();
  expect(error).toBeInstanceOf(Error);
  expect((error as Error).message).toBe('BLOCKED: L7 applicability APPLICABILITY_UNEVALUABLE:lm708_evidence');
  expect((error as Error).message).not.toContain(leak);
});

test('r3 non-admitted run + unevaluable keeps the unchanged absent path (no BLOCKED)', async () => {
  for (const answer of [{ admitted: false, reason: 'RIG_ONLY_NOT_REQUESTED' }, { admitted: false, reason: 'RIG_ONLY_REFUSED_UNDER_CI:CI' },
    { admitted: true, entries: [entry('flows/journeys/console-admin-controls.spec.ts')] }] as RigOnlyAdmission[]) {
    const spy = admission(answer);
    const result = await l7.l7PresentApplies(EXPRESSION, evaluator('throw').evaluate, spy.fn);
    expect(result).toEqual({ present: false, reason: 'APPLICABILITY_UNEVALUABLE' });
    expect(spy.calls.length, 'the admission decided it is not an admitted rig run').toBeGreaterThan(0);
  }
  // The spec's no-rig skip is untouched: the call site and the gate strings are byte-for-byte as before.
  const spec = readFileSync(new URL('../flows/journeys/two-tenant-isolation.spec.ts', import.meta.url), 'utf8');
  expect(spec).toContain("leg.id === 'L7' && (await l7PresentApplies(leg.applies_when, coreApplicability)).present");
  expect(spec).toContain("test.skip(!journeyRunAdmitted('flows/journeys/two-tenant-isolation.spec.ts'), JOURNEY_PUBLICATION_GAP);");
});

test('r3 an accepted publication without a rig admission is not a selfhost rig: env term FALSE, unevaluable not BLOCKED', async () => {
  const lib = readFileSync(new URL('../lib/ee-sandbox-l7.ts', import.meta.url), 'utf8');
  expect(lib, 'the env term never goes through journeyRunAdmitted or the publication shortcut')
    .not.toMatch(/journeyRunAdmitted|JOURNEY_PUBLICATION_ACCEPTED/);
  expect(lib).toMatch(/rigOnlyJourneyAdmission/);
  const dir = mkdtempSync(join(tmpdir(), 'l7-r3-'));
  try {
    const list = join(dir, 'rig-only-journeys.json');
    writeFileSync(list, JSON.stringify({ entries: [entry(L7_SPEC)] }));
    const files = { list, admission: join(dir, '.rig-only-journeys') };
    // Publication accepted (as an environment claim) and no admission file: the real predicate says not admitted.
    await withEnv({ JOURNEY_PUBLICATION_ACCEPTED: '1' }, async () => {
      const real = () => rigOnlyJourneyAdmission({ JOURNEY_PUBLICATION_ACCEPTED: '1' }, files);
      expect(l7.selfhostRigAdmitted(real)).toBe(false);
      const spy = admission({ admitted: false, reason: 'RIG_ONLY_NOT_REQUESTED' });
      expect(await l7.l7PresentApplies(EXPRESSION, evaluator('capability').evaluate, spy.fn)).toEqual({ present: false, reason: 'ABSENCE' });
      expect(spy.calls.length).toBeGreaterThan(0);
      expect(await l7.l7PresentApplies(EXPRESSION, evaluator('throw').evaluate, real))
        .toEqual({ present: false, reason: 'APPLICABILITY_UNEVALUABLE' });
    });
    // The same real predicate with the admission file binding the list: TRUE; under a CI marker: FALSE.
    writeFileSync(files.admission, createHash('sha256').update(readFileSync(list)).digest('hex'));
    expect(l7.selfhostRigAdmitted(() => rigOnlyJourneyAdmission({}, files))).toBe(true);
    expect(l7.selfhostRigAdmitted(() => rigOnlyJourneyAdmission({ CI: 'true' }, files))).toBe(false);
  } finally { rmSync(dir, { recursive: true, force: true }); }
});

// ---- r4: distinct fixed BLOCKED reason codes on an admitted rig run.

const UNKNOWN_ENV = 'BLOCKED: L7 applicability APPLICABILITY_UNEVALUABLE:unknown_env_term';
const LM708_EVIDENCE = 'BLOCKED: L7 applicability APPLICABILITY_UNEVALUABLE:lm708_evidence';
const LEAK = 'lm708-message-sbx-private-value';
async function blockedText(run: () => Promise<unknown>): Promise<string | undefined> {
  try { await run(); } catch (error) { return (error as Error).message; }
  return undefined;
}
// l7PresentApplies accepts only the leg's exact applies_when, so an unknown env term is driven through
// legPresentApplies, the same decision without that guard.
const throwing: Evaluate = async () => { throw new Error(LEAK); };
const odd = (async () => ({ branch: 'pending' })) as unknown as Evaluate;

test('r4 evaluateLegApplicability names the cause of unevaluable with a small fixed enum', async () => {
  expect(await l7.evaluateLegApplicability('served:ee-sandbox-engine & env:other', evaluator('capability').evaluate, ADMITTED))
    .toEqual({ admitted: true, outcome: 'unevaluable', cause: 'unknown_env_term' });
  expect(await l7.evaluateLegApplicability(EXPRESSION, throwing, ADMITTED))
    .toEqual({ admitted: true, outcome: 'unevaluable', cause: 'lm708_evidence' });
  expect(await l7.evaluateLegApplicability(EXPRESSION, odd, ADMITTED))
    .toEqual({ admitted: true, outcome: 'unevaluable', cause: 'lm708_evidence' });
  expect(await l7.evaluateLegApplicability('served:ee-sandbox-engine & env:other', throwing, ADMITTED))
    .toEqual({ admitted: true, outcome: 'unevaluable', cause: 'unknown_env_term' });
  expect(await l7.evaluateLegApplicability(EXPRESSION, evaluator('capability').evaluate, ADMITTED))
    .toEqual({ admitted: true, outcome: 'capability' });
});

test('r4 admitted + unknown env term fails BLOCKED with exactly the unknown_env_term text', async () => {
  const expression = 'served:ee-sandbox-engine & env:other-secret-term';
  const text = await blockedText(() => l7.legPresentApplies(expression, evaluator('capability').evaluate, ADMITTED));
  expect(text).toBe(UNKNOWN_ENV);
  expect(text).not.toContain('other-secret-term');
});

test('r4 admitted + evaluator throws fails BLOCKED with exactly the lm708_evidence text, value-free', async () => {
  const text = await blockedText(() => l7.l7PresentApplies(EXPRESSION, throwing, ADMITTED));
  expect(text).toBe(LM708_EVIDENCE);
  for (const part of [LEAK, 'served:ee-sandbox-engine', 'env:selfhost-rig']) expect(text).not.toContain(part);
});

test('r4 admitted + evaluator answers a non-branch value fails BLOCKED with the lm708_evidence text', async () => {
  expect(await blockedText(() => l7.l7PresentApplies(EXPRESSION, odd, ADMITTED))).toBe(LM708_EVIDENCE);
});

test('r4 admitted + both an unknown env term and a throwing evaluator reports unknown_env_term', async () => {
  const text = await blockedText(() => l7.legPresentApplies('served:ee-sandbox-engine & env:other', throwing, ADMITTED));
  expect(text).toBe(UNKNOWN_ENV);
  expect(text).not.toContain(LEAK);
});

test('r4 non-admitted runs return exactly what they returned before', async () => {
  for (const evaluate of [throwing, odd]) {
    expect(await l7.l7PresentApplies(EXPRESSION, evaluate, NOT_REQUESTED)).toEqual({ present: false, reason: 'APPLICABILITY_UNEVALUABLE' });
  }
  expect(await l7.legPresentApplies('served:ee-sandbox-engine & env:other', throwing, NOT_REQUESTED))
    .toEqual({ present: false, reason: 'APPLICABILITY_UNEVALUABLE' });
  expect(await l7.l7PresentApplies(EXPRESSION, evaluator('capability').evaluate, NOT_REQUESTED)).toEqual({ present: false, reason: 'ABSENCE' });
});

// ---- r6: A's EE tenant digest from A's scope with EE's formula, passed to the reader; a distinguishable mismatch.

test('r6 eeTenantDigest is EE\'s formula: sha256(org NUL workspace), lowercase hex, first 32; t8 its first 8', () => {
  const digest = l7.eeTenantDigest('org-fixture-a', 'ws-fixture-a');
  expect(digest).toBe('3987bf4b6b3c29f946c2ca418b4dcbc7');
  expect(digest.slice(0, 8)).toBe('3987bf4b');
  expect(digest).toBe(createHash('sha256').update('org-fixture-a\u0000ws-fixture-a').digest('hex').slice(0, 32));
  expect(l7.eeTenantDigest('org-fixture-a', 'ws-fixture-b')).not.toBe(digest);
  expect(l7.eeTenantDigest('org-fixture-a\u0000ws', '-fixture-a')).not.toBe(digest);
});

/** A docker with no id-label match: the claim-name ps answers `claimed` per tenant prefix, the diagnostic ps `diag`. */
function claimWorld(opts: { claimed?: (t8: string) => string; diag?: string }) {
  const w = world({});
  const argv: string[][] = [];
  const claimName = /^name=\^\/\?omega-wsbx-([0-9a-f]{8})-([A-Za-z0-9]+)-\[0-9a-f\]\{12\}\$$/;
  const run: DockerRun = args => {
    argv.push(args);
    const last = args[args.length - 1];
    if (args[0] === 'ps') {
      if (last.startsWith('name=^/?omega-wsbx-[0-9a-f]{8}-')) return opts.diag ?? '';
      const match = claimName.exec(last);
      return match ? (opts.claimed?.(match[1]) ?? '') : '';
    }
    if (args[0] === 'container') return JSON.stringify([{ Id: CID, Name: '/omega-wsbx-3987bf4b-sbx1-0123456789ab', Image: 'i',
      State: { Running: true, StartedAt: 't' }, Config: { Labels: { 'omega.workspace-sandbox': '1', 'omega.workspace-sandbox.pool': '1' } },
      Mounts: MOUNTS }]);
    return w.run(args);
  };
  return { ...w, run, argv };
}
async function claimRun(opts: Parameters<typeof claimWorld>[0]) {
  const w = claimWorld(opts);
  const failures: string[] = [];
  let error: unknown;
  let result: { refused: boolean; intact: boolean } | undefined;
  try {
    result = await runL7Present({ send: w.send, docker: w.run, owner: OWNER_A, suffix: 's',
      foreign: [{ label: 'ownerB', actor: { n: 'B' } }],
      softTrue: (c, m) => { if (!c) failures.push(m); }, attach: async () => {} });
  } catch (caught) { error = caught; }
  return { error: error as Error | undefined, failures, result, argv: w.argv, log: w.log };
}

test('r6 the L7 leg passes A\'s computed digest to the reader: the claim-name ps carries 3987bf4b and finds the claimed container', async () => {
  const { error, failures, result, argv } = await claimRun({ claimed: t8 => (t8 === '3987bf4b' ? `${CID}\n` : '') });
  expect(error).toBeUndefined();
  expect(failures).toEqual([]);
  expect(result).toEqual({ refused: true, intact: true });
  const claimPs = argv.filter(args => args[0] === 'ps' && args.some(arg => arg.includes('omega.workspace-sandbox.pool=1')));
  expect(claimPs.length).toBeGreaterThan(0);
  for (const args of claimPs) expect(args[args.length - 1]).toBe('name=^/?omega-wsbx-3987bf4b-sbx1-[0-9a-f]{12}$');
});

test('r6 zero with A\'s t8 and one under another t8 fails the leg BLOCKED L7_TENANT_DIGEST_MISMATCH, no inspect or cp, cleanup as A', async () => {
  const { error, argv, log } = await claimRun({ diag: `${CID}\n` });
  expect(error?.message).toBe('BLOCKED: L7 sandbox engine L7_TENANT_DIGEST_MISMATCH');
  expect(argv.filter(args => args[0] !== 'ps')).toEqual([]);
  expect(argv.filter(args => args[0] === 'ps')).toHaveLength(3);
  expect(log.some(line => line.startsWith('B '))).toBe(false);
  expect(log[log.length - 1]).toBe('A DELETE /sbx-1');
  expect(error!.message.replace('L7_TENANT_DIGEST_MISMATCH', '')).not.toMatch(/[0-9a-f]{4,}/);
  for (const value of ['3987bf4b', CID, 'sbx', 'omega-wsbx']) expect(error!.message).not.toContain(value);
});

test('r6 zero with A\'s t8 and zero or two under any t8 fails the leg BLOCKED NO_CONTAINER', async () => {
  for (const diag of ['', `${CID}\n${'cd'.repeat(32)}\n`]) {
    const { error, argv } = await claimRun({ diag });
    expect(error?.message, JSON.stringify(diag)).toBe('BLOCKED: L7 sandbox engine NO_CONTAINER');
    expect(argv.filter(args => args[0] !== 'ps')).toEqual([]);
    // the id-label ps, the claim-name ps with A's t8, then the one diagnostic ps
    expect(argv.map(args => args[args.length - 1])).toEqual(['label=omega.workspace-sandbox.id=sbx-1',
      'name=^/?omega-wsbx-3987bf4b-sbx1-[0-9a-f]{12}$', 'name=^/?omega-wsbx-[0-9a-f]{8}-sbx1-[0-9a-f]{12}$']);
  }
});
