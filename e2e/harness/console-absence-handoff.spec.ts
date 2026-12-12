// Offline checks of the Console absence helper's admitted-organization hand-off
// (flows/journeys/console-absence.ts checkConsoleAbsence). No stack, no browser, no
// provisioning: the scope actors, probe, request client and Walk are in-memory fakes,
// the LM-708 reader and the positive body are injected, and skipping is observed
// through an injected skip function instead of ending the test.
import { test, expect } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { checkConsoleAbsence, type ConsoleLeg } from '../flows/journeys/console-absence';

const HERE = dirname(fileURLToPath(import.meta.url));
const E2E_DIR = join(HERE, '..');
const source = (rel: string) => readFileSync(join(E2E_DIR, rel), 'utf8');

const LEG: ConsoleLeg = {
  id: 'L9', title: 'A synthetic leg', applies_when: 'tuple:T-FULL & admitted:console',
  flags_required: [], steps: ['step'], pass_criteria: 'criterion',
  gap: 'HR-SYN-01: synthetic owed product piece', reads: ['/omega/api/workspace/synthetic'],
};

class Skipped extends Error {}
type Binding = { digest: string | null; branch: string | null; reason: string | null };
const CAPABILITY: Binding = { digest: `sha256:${'f'.repeat(64)}`, branch: 'capability', reason: null };

interface Setup {
  allowed: boolean[]; // ownerA, member, ownerB, the one org-B member
  stack: 'standalone' | 'hosted';
  binding: Binding;
  positive: 'present' | 'absent';
  priorErrors: number;
  capabilitiesFail: boolean;
}
const base: Setup = { allowed: [true, true, true, true], stack: 'standalone', binding: CAPABILITY,
  positive: 'present', priorErrors: 0, capabilitiesFail: false };

async function run(overrides: Partial<Setup>) {
  const s = { ...base, ...overrides };
  const ids = ['owner-a', 'member', 'owner-b', 'org-b-member'];
  const org = (i: number) => (i < 2 ? 'org-a' : 'org-b');
  const actor = (i: number) => ({ id: ids[i], organizationId: org(i), workspaceId: `ws-${org(i)}` });
  const actors = ids.map((_, i) => actor(i));
  const requests: string[] = [];
  const attachments: { name: string; body: Record<string, unknown> }[] = [];
  const handoffs: { journey: string; leg: string }[] = [];
  const skips: string[] = [];
  let readerCalls = 0;
  const scopeActors = {
    ownerA: actors[0], member: actors[1], ownerB: actors[2], orgBMembers: [actors[3]],
    headers: () => ({}),
    send: async (who: { id: string }) => {
      if (s.capabilitiesFail) return { status: 503, body: { features: {} } };
      const allowed = s.allowed[ids.indexOf(who.id)];
      return { status: 200, body: { features: { omega_console: { allowed, reason_code: 'synthetic' } } } };
    },
  };
  const fixtures = {
    scopeActors, request: { get: async (url: string) => { requests.push(url);
      return { status: () => 404, dispose: async () => undefined }; } },
    scopeProbe: { pg: async () => [{ product: null, access: null }] },
    walk: { receipt: { extra: {} as Record<string, unknown> },
      open: async () => { throw new Error('REHEARSAL_REACHED'); } },
  };
  const info = {
    project: { use: { browserName: 'chromium' } },
    errors: Array.from({ length: s.priorErrors }, () => new Error('soft assertion')),
    annotations: [] as { type: string; description: string }[],
    attach: async (name: string, o: { body: string }) => { attachments.push({ name, body: JSON.parse(o.body) }); },
  };
  const hooks = {
    lm708: async () => { readerCalls += 1; return s.binding; },
    skip: (reason: string): never => { skips.push(reason); throw new Skipped(reason); },
    ...(s.positive === 'present' ? { positive: async (ctx: { journey: string; leg: ConsoleLeg }) => {
      handoffs.push({ journey: ctx.journey, leg: ctx.leg.id }); } } : {}),
  };
  const saved = { stack: process.env.E2E_STACK, profile: process.env.E2E_GATEWAY_PROFILE };
  process.env.E2E_STACK = s.stack;
  delete process.env.E2E_GATEWAY_PROFILE; // the stock profile
  let error: unknown = null;
  try {
    // The fifth argument is the hand-off seam under test.
    await (checkConsoleAbsence as (...a: unknown[]) => Promise<void>)('J99', LEG, fixtures, info, hooks);
  } catch (e) { error = e; } finally {
    if (saved.stack === undefined) delete process.env.E2E_STACK; else process.env.E2E_STACK = saved.stack;
    if (saved.profile !== undefined) process.env.E2E_GATEWAY_PROFILE = saved.profile;
  }
  const results = attachments.filter(a => a.name === 'console-leg-result').map(a => a.body);
  return { error, skips, handoffs, requests, results, readerCalls, info };
}

for (const stack of ['standalone', 'hosted'] as const) {
  test(`absence hand-off: an admitted org on ${stack} runs the leg's positive body instead of skipping`, async () => {
    const out = await run({ stack });
    expect(out.error).toBeNull();
    expect(out.skips).toEqual([]);
    expect(out.handoffs).toEqual([{ journey: 'J99', leg: 'L9' }]);
    expect(out.readerCalls).toBeGreaterThan(0);
    const record = out.results.at(-1)!;
    expect(record.status).toBe('HANDED-OFF');
    expect(record.capabilityPassed).toBe(false); // the positive body owns the capability result
    expect(record.releaseAccepted).toBe(false);
    expect(record.lm708).toBe(CAPABILITY.digest);
  });

  test(`absence hand-off: an admitted org on ${stack} with no positive body is BLOCKED with the gap, never ABSENT or PASS`, async () => {
    const out = await run({ stack, positive: 'absent' });
    expect(out.error).toBeInstanceOf(Skipped);
    expect(out.handoffs).toEqual([]);
    expect(out.skips).toHaveLength(1);
    expect(out.skips[0]).toContain(LEG.gap);
    expect(out.results).toHaveLength(1); // recorded once, before the skip
    const record = out.results[0];
    expect(record.state).toBe('BLOCKED');
    expect(record.status).not.toBe('ABSENT');
    expect(record.status).not.toBe('PASS');
    expect(record.owed).toBe(LEG.gap);
    expect(record.capabilityPassed).toBe(false);
    expect(record.releaseAccepted).toBe(false);
  });

  test(`absence hand-off: on ${stack} an unevaluable LM-708 reader is BLOCKED with its reason, recorded before the skip`, async () => {
    const reason = 'APPLICABILITY_EVIDENCE_MISSING:LM-708';
    const out = await run({ stack, binding: { digest: null, branch: null, reason } });
    expect(out.error).toBeInstanceOf(Skipped);
    expect(out.handoffs).toEqual([]);
    expect(out.skips).toHaveLength(1);
    expect(out.skips[0]).toContain(reason);
    expect(out.results).toHaveLength(1);
    expect(out.results[0].state).toBe('BLOCKED');
    expect(out.results[0].stateReason).toBe(reason);
    expect(out.results[0].lm708Reason).toBe(reason);
    expect(out.results[0].capabilityPassed).toBe(false);
  });

  test(`absence hand-off: on ${stack} a reader branch other than capability never hands an admitted org off`, async () => {
    const out = await run({ stack, binding: { digest: CAPABILITY.digest, branch: 'absence', reason: null } });
    expect(out.error).toBeInstanceOf(Skipped);
    expect(out.handoffs).toEqual([]);
    expect(out.results).toHaveLength(1);
    expect(out.results[0].state).toBe('BLOCKED');
    expect(out.results[0].status).not.toBe('ABSENT');
  });

  test(`absence hand-off: on ${stack} a soft assertion already recorded is not erased by the hand-off`, async () => {
    const out = await run({ stack, priorErrors: 1 });
    expect(out.error).not.toBeNull();
    expect(out.handoffs).toEqual([]);
    expect(out.skips).toEqual([]);
  });
}

test('absence hand-off: a non-admitted org on another composition keeps the composition BLOCKED skip, reader unused for the decision', async () => {
  const out = await run({ stack: 'hosted', allowed: [false, false, false, false], binding: { digest: null, branch: null,
    reason: 'APPLICABILITY_EVIDENCE_MISSING:LM-708' } });
  expect(out.error).toBeInstanceOf(Skipped);
  expect(out.handoffs).toEqual([]);
  expect(out.skips).toEqual(['HARNESS-GAP HR-CJ-01: LM-708 tuple/served/admitted/flags reader and Console composition required; ' +
    'only standalone-stock denial rehearsal is executable']);
  expect(out.results).toHaveLength(1);
  expect(out.results[0]).toMatchObject({ state: 'BLOCKED', stateReason: 'HR-CJ-01:composition-not-standalone-stock',
    status: 'HARNESS-GAP', arm: 'absence', capabilityPassed: false });
});

test('absence hand-off: an unreadable capabilities answer on another composition is not admission', async () => {
  const out = await run({ stack: 'hosted', capabilitiesFail: true });
  expect(out.error).toBeInstanceOf(Skipped);
  expect(out.handoffs).toEqual([]);
  expect(out.results[0].stateReason).toBe('HR-CJ-01:composition-not-standalone-stock');
});

test('absence hand-off: a non-admitted standalone-stock org still runs the denial rehearsal, with no hand-off and no skip', async () => {
  const out = await run({ allowed: [false, false, false, false], binding: { digest: null, branch: null,
    reason: 'APPLICABILITY_EVIDENCE_MISSING:LM-708' } });
  // The fake Walk refuses to open a browser context: the rehearsal got that far.
  expect(String(out.error)).toContain('REHEARSAL_REACHED');
  expect(out.handoffs).toEqual([]);
  expect(out.skips).toEqual([]);
  const probed = out.requests.map(url => new URL(url).pathname);
  expect(probed).toEqual(expect.arrayContaining(['/omega/api/workspace/capabilities', '/omega/console/', ...LEG.reads]));
  expect(out.results.at(-1)).toMatchObject({ state: 'WITHDRAWN', stateReason: 'absence-branch:non-admitted-orgs',
    arm: 'absence', capabilityPassed: false });
});

test('absence hand-off: every existing denial assertion is still in the helper', () => {
  const text = source('flows/journeys/console-absence.ts');
  for (const pinned of [
    "expect(consoleDecision.allowed, 'Console admission is false').toBe(false)",
    'expect.soft(response.status(), `${journey}.${leg.id} absent ${originName} ${path}`).toBe(404)',
    'installation-off Console retains its URL',
    'installation-off Console explains why it is unavailable',
    'installation-off Console gives the exact admin remedy',
    'installation-off panel offers instructions, not a setup action',
    'non-admitted Console has no embedded daemon',
    'installation-off Console has no active frame or viewer root',
    'installation-off Console makes no data, asset or signer requests',
    "expect(after, 'both orgs retain exact capabilities after denial probes').toEqual(before)",
    "expect(await rolloutSnapshot(probe, orgs), 'both orgs retain exact rollout storage').toEqual(storageBefore)",
    '// A soft assertion must never be erased by the explicit positive-path skip.',
    "expect(info.errors.length, `${journey}.${leg.id} denial assertions`).toBe(0)",
    'HARNESS-GAP HR-CJ-01: admitted Console requires LM-708 and host assertion fixtures. ${leg.gap}',
  ]) expect(text, pinned).toContain(pinned);
});

const NINE_TITLES = [
  'flows/journeys/console-core-run.spec.ts:51:3 › JRN-E2E-016.L1: J16.L1 Create and run an agent via BYOK',
  'flows/journeys/console-core-run.spec.ts:51:3 › JRN-E2E-016.L2: J16.L2 Stream output and stop a run',
  'flows/journeys/console-core-run.spec.ts:51:3 › JRN-E2E-016.L3: J16.L3 Open the exact run trace in Observe',
  'flows/journeys/console-core-run.spec.ts:51:3 › JRN-E2E-016.L4: J16.L4 Show truncation and recover after switching context',
  'flows/journeys/console-core-run.spec.ts:51:3 › JRN-E2E-016.L5: J16.L5 Run the agent with one platform key',
  'flows/journeys/console-admin-controls.spec.ts:46:3 › JRN-E2E-017.L-A: J17.L-A Stop organization runs and pause automation',
  'flows/journeys/console-admin-controls.spec.ts:46:3 › JRN-E2E-017.L-B: J17.L-B Transfer and recover an agent business owner',
  'flows/journeys/console-admin-controls.spec.ts:46:3 › JRN-E2E-017.L-C: J17.L-C Enforce administrator tool policy before execution',
  'flows/journeys/console-admin-controls.spec.ts:46:3 › JRN-E2E-017.L-D: J17.L-D Export tenant-attributed spans to a customer collector',
].sort();

test('absence hand-off: the nine rig-only Console journey titles, files and lines are unchanged', () => {
  const cli = join(E2E_DIR, 'node_modules', '@playwright', 'test', 'cli.js');
  const listing = execFileSync(process.execPath, [cli, 'test', '--list',
    'flows/journeys/console-core-run.spec.ts', 'flows/journeys/console-admin-controls.spec.ts'],
  { cwd: E2E_DIR, encoding: 'utf8', timeout: 100_000 });
  const listed = listing.split('\n').map(line => /(flows\/journeys\/[\w-]+\.spec\.ts:(?:46|51):3 › JRN-E2E-01[67]\..*)$/.exec(line)?.[1])
    .filter((title): title is string => title !== undefined).sort();
  expect(listed).toEqual(NINE_TITLES);
});

test('absence hand-off: only J16 L1-L3 are handed a positive body; L4, L5 and J17 stay blocked', () => {
  const core = source('flows/journeys/console-core-run.spec.ts');
  expect(core).toMatch(/const J16_HANDOFF_LEGS: readonly string\[\] = \['L1', 'L2', 'L3'\];/);
  expect(core).toMatch(/J16_HANDOFF_LEGS\.includes\(leg\.id\)/);
  expect(source('flows/journeys/console-admin-controls.spec.ts')).not.toMatch(/positive/);
});
