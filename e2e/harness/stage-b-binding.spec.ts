// Stage B binding reader for the Console journeys: offline checks. No stack, no browser, no
// provisioning. Each check imports the module under test inside its own test, so a missing
// module fails that test by name.
import { test, expect } from '@playwright/test';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, rmSync, readFileSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const E2E_DIR = fileURLToPath(new URL('../', import.meta.url));
const SEAM = 'STAGE_B_BINDING';
const ENGINES = ['chromium', 'firefox', 'webkit'];
const PATHS = ['success', 'assertion-failure', 'goto-timeout', 'setup-failure', 'test-timeout', 'worker-crash'];
const sha = (value: string | Buffer) => createHash('sha256').update(value).digest('hex');
const HEAD = 'a'.repeat(40);
const UNION = 'b'.repeat(64);
const DIGESTS = { edgeDigest: 'c'.repeat(64), eeDigest: 'd'.repeat(64), observerDigest: 'e'.repeat(64) };

type Json = Record<string, any>;
interface RecordSet { env: NodeJS.ProcessEnv; dir: string; binding: Json; files: Record<string, string> }
// A synthetic record set: a binding file naming three records by path and sha256.
function recordSet(change: (parts: { binding: Json; derivation: Json; acceptance: Json; failure: Json }) => void = () => {},
  options: { shaOverride?: string | null } = {}): RecordSet {
  const dir = mkdtempSync(path.join(tmpdir(), 'stage-b-'));
  const stageA = { stageAExport: STAGE_A_EXPORT, stageABase: STAGE_A_BASE };
  const derivation: Json = { schema: 'stage-b-derivation/v1', candidateHead: HEAD, unionDigest: UNION, phase: 'phase-1', ...DIGESTS };
  const acceptance: Json = { schema: 'stage-b-runtime-acceptance/v1', candidateHead: HEAD, unionDigest: UNION, ...DIGESTS };
  const failure: Json = {
    schema: 'j04-failure-qualification/v1', verdict: 'QUALIFIED',
    engines: Object.fromEntries(ENGINES.map(engine => [engine, {
      paths: Object.fromEntries(PATHS.map(name => [name, 'pass'])), canaryOccurrences: 0, captureFiles: 0 }])),
  };
  const binding: Json = {
    schema: 'stage-b-binding/v1', version: 1,
    candidatePath: path.join(dir, 'candidate.json'), expectedDigest: `sha256:${'f'.repeat(64)}`,
    stack: { tuple: { id: 'synthetic' }, source: { id: 'synthetic' }, approvedParts: ['part'], lm708Digest: '1'.repeat(64) },
    tuples: { synthetic: { id: 'synthetic' } },
    browser: 'chromium', phase: 'phase-1', candidateHead: HEAD, unionDigest: UNION, ...stageA,
    qualifiedEngines: ENGINES, tenantOrgHandles: ['org-one', 'org-two'], admissionInput: { synthetic: true },
  };
  change({ binding, derivation, acceptance, failure });
  const files: Record<string, string> = {};
  const record = (name: string, value: Json) => {
    const file = path.join(dir, `${name}.json`);
    const bytes = JSON.stringify(value);
    writeFileSync(file, bytes);
    files[name] = file;
    return { path: file, sha256: sha(bytes) };
  };
  binding.records ??= {
    derivation: record('derivation', derivation),
    runtimeAcceptance: record('acceptance', acceptance),
    failureReceipt: record('failure', failure),
  };
  const file = path.join(dir, 'binding.json');
  const bytes = JSON.stringify(binding);
  writeFileSync(file, bytes);
  const env: NodeJS.ProcessEnv = { E2E_STAGE_B_BINDING: file };
  if (options.shaOverride !== null) env.E2E_STAGE_B_BINDING_SHA256 = options.shaOverride ?? sha(bytes);
  return { env, dir, binding, files };
}
// Filled in from the module under test by the first import below.
let STAGE_A_EXPORT = '', STAGE_A_BASE = '';
test.beforeAll(async () => {
  const seams = await import('../flows/journeys/console-core-seams');
  STAGE_A_EXPORT = seams.STAGE_A.exportManifest;
  STAGE_A_BASE = seams.STAGE_A.baseRoot;
});

function fakeInfo(title = 'JRN-E2E-004.L1.baseline: synthetic', browserName = 'chromium') {
  const attachments: Json[] = [];
  const info = { title, testId: title, retry: 0, workerIndex: 0, repeatEachIndex: 0, status: 'passed', errors: [],
    file: path.join(E2E_DIR, 'flows/walks/host-channel-revocation.spec.ts'),
    config: { workers: 1 }, project: { name: '', retries: 0, use: { browserName } },
    attach: async (_name: string, options: { body: string }) => { attachments.push(JSON.parse(options.body)); } } as any;
  return { info, attachments };
}
async function read(env: NodeJS.ProcessEnv, info = fakeInfo().info, browserName: string | undefined = 'chromium') {
  const { readStageBBinding } = await import('../flows/journeys/stage-b-binding');
  const runtime = browserName === undefined ? undefined : { browserName } as any;
  try { return { binding: readStageBBinding(info, runtime, env), error: null as any }; }
  catch (error: any) { return { binding: null, error }; }
}
const blocked = (outcome: { binding: unknown; error: any }) => {
  expect(outcome.binding).toBeNull();
  expect(outcome.error?.name).toBe('ConsoleCoreBlocked');
  expect(outcome.error?.seam).toBe(SEAM);
  expect(outcome.error?.message).toBe(`BLOCKED:${SEAM}`);
};

test('stage b reader: no environment keeps the same block reason and class as before', async () => {
  const outcome = await read({});
  blocked(outcome);
  const { requireProducer, ConsoleCoreBlocked } = await import('../flows/journeys/console-core-seams');
  let base: any;
  try { requireProducer(SEAM); } catch (error) { base = error; }
  expect(base instanceof ConsoleCoreBlocked).toBe(true);
  expect(outcome.error.message).toBe(base.message);
  expect(outcome.error.code).toBe(base.code);
  expect(outcome.error instanceof ConsoleCoreBlocked).toBe(true);
});

test('stage b reader: a wrong or missing sha is blocked', async () => {
  blocked(await read(recordSet(() => {}, { shaOverride: 'a'.repeat(64) }).env));
  blocked(await read(recordSet(() => {}, { shaOverride: null }).env));
  blocked(await read(recordSet(() => {}, { shaOverride: 'not-a-digest' }).env));
});

test('stage b reader: a Stage A mismatch is blocked', async () => {
  blocked(await read(recordSet(({ binding }) => { binding.stageAExport = '0'.repeat(64); }).env));
  blocked(await read(recordSet(({ binding }) => { binding.stageABase = '0'.repeat(64); }).env));
});

test('stage b reader: self-asserted booleans with no records are blocked', async () => {
  const set = recordSet(({ binding }) => {
    binding.stageBDerivationAccepted = true; binding.allContextValueFreeObserverAccepted = true;
    binding.failureEmitterAccepted = true; binding.actualEdgeAndEEBound = true;
    binding.records = {};
  });
  blocked(await read(set.env));
});

test('stage b reader: a record whose referenced digest does not re-hash is blocked', async () => {
  for (const name of ['derivation', 'acceptance', 'failure'] as const) {
    const set = recordSet();
    writeFileSync(set.files[name], `${readFileSync(set.files[name], 'utf8')} `);
    blocked(await read(set.env));
  }
  const wrongDigest = recordSet(({ binding }) => {
    binding.records = {
      derivation: { path: path.join(tmpdir(), 'missing-record.json'), sha256: '9'.repeat(64) },
      runtimeAcceptance: { path: path.join(tmpdir(), 'missing-record.json'), sha256: '9'.repeat(64) },
      failureReceipt: { path: path.join(tmpdir(), 'missing-record.json'), sha256: '9'.repeat(64) },
    };
  });
  blocked(await read(wrongDigest.env));
});

test('stage b reader: records that do not bind the candidate or the receipt are blocked', async () => {
  blocked(await read(recordSet(({ derivation }) => { derivation.candidateHead = '1'.repeat(40); }).env));
  blocked(await read(recordSet(({ derivation }) => { derivation.unionDigest = '1'.repeat(64); }).env));
  blocked(await read(recordSet(({ acceptance }) => { acceptance.edgeDigest = '1'.repeat(64); }).env));
  blocked(await read(recordSet(({ acceptance }) => { acceptance.observerDigest = '1'.repeat(64); }).env));
  blocked(await read(recordSet(({ derivation }) => { derivation.schema = 'stage-b-derivation/v0'; }).env));
  blocked(await read(recordSet(({ failure }) => { failure.verdict = 'UNQUALIFIED'; }).env));
  blocked(await read(recordSet(({ failure }) => { delete failure.engines.webkit; }).env));
  blocked(await read(recordSet(({ failure }) => { failure.engines.firefox.canaryOccurrences = 1; }).env));
  blocked(await read(recordSet(({ failure }) => { failure.engines.chromium.paths['worker-crash'] = 'fail'; }).env));
  blocked(await read(recordSet(({ failure }) => { failure.schema = 'j07-g5a-qualification/v1'; }).env));
});

test('stage b reader: a malformed binding field is blocked', async () => {
  const cases: [string, (binding: Json) => void][] = [
    ['schema', binding => { binding.schema = 'stage-b-binding/v0'; }],
    ['version', binding => { binding.version = 2; }],
    ['head', binding => { binding.candidateHead = 'abc'; }],
    ['union', binding => { binding.unionDigest = 'abc'; }],
    ['phase', binding => { binding.phase = ''; }],
    ['browser', binding => { binding.browser = 'firefox'; }],
    ['engine name', binding => { binding.browser = 'netscape'; }],
    ['same tenants', binding => { binding.tenantOrgHandles = ['org-one', 'org-one']; }],
    ['empty tenant', binding => { binding.tenantOrgHandles = ['org-one', '']; }],
    ['one tenant', binding => { binding.tenantOrgHandles = ['org-one']; }],
    ['admission', binding => { delete binding.admissionInput; }],
    ['engines', binding => { binding.qualifiedEngines = 'chromium'; }],
    ['stack', binding => { binding.stack = null; }],
    ['expected digest', binding => { binding.expectedDigest = 'nope'; }],
  ];
  for (const [name, change] of cases) {
    const outcome = await read(recordSet(({ binding }) => change(binding)).env);
    expect(outcome.error?.seam, name).toBe(SEAM);
    expect(outcome.binding, name).toBeNull();
  }
});

test('stage b reader: a record that is a link, too large or not a regular file is blocked', async () => {
  const linked = recordSet();
  const real = linked.files.derivation;
  const link = path.join(linked.dir, 'link.json');
  symlinkSync(real, link);
  linked.binding.records.derivation.path = link;
  const bindingFile = linked.env.E2E_STAGE_B_BINDING!;
  writeFileSync(bindingFile, JSON.stringify(linked.binding));
  linked.env.E2E_STAGE_B_BINDING_SHA256 = sha(readFileSync(bindingFile));
  blocked(await read(linked.env));
  const huge = recordSet(({ derivation }) => { derivation.padding = 'x'.repeat(300 * 1024); });
  blocked(await read(huge.env));
  const directory = recordSet();
  const dirBinding = JSON.parse(readFileSync(directory.env.E2E_STAGE_B_BINDING!, 'utf8'));
  dirBinding.records.failureReceipt.path = directory.dir;
  writeFileSync(directory.env.E2E_STAGE_B_BINDING!, JSON.stringify(dirBinding));
  directory.env.E2E_STAGE_B_BINDING_SHA256 = sha(readFileSync(directory.env.E2E_STAGE_B_BINDING!));
  blocked(await read(directory.env));
});

test('stage b reader: a good synthetic record set returns one frozen binding per test', async () => {
  const set = recordSet();
  const { info } = fakeInfo();
  const first = await read(set.env, info);
  expect(first.error).toBeNull();
  const binding = first.binding!;
  expect(Object.isFrozen(binding)).toBe(true);
  expect(Object.isFrozen(binding.stack)).toBe(true);
  expect(binding.browser).toBe('chromium');
  expect(binding.candidateHead).toBe(HEAD);
  expect(binding.unionDigest).toBe(UNION);
  expect(binding.stageAExport).toBe(STAGE_A_EXPORT);
  expect([binding.stageBDerivationAccepted, binding.allContextValueFreeObserverAccepted, binding.failureEmitterAccepted,
    binding.actualEdgeAndEEBound]).toEqual([true, true, true, true]);
  expect(binding.qualifiedEngines).toEqual(ENGINES);
  expect(binding.tenantOrgHandles).toEqual(['org-one', 'org-two']);
  // The same test gets the same object (a spec compares by identity); another test gets its own.
  expect((await read(set.env, info)).binding).toBe(binding);
  expect((await read(set.env, fakeInfo().info)).binding).not.toBe(binding);
});

test('stage b reader: the booleans come from the records, never from the file', async () => {
  const lying = recordSet(({ binding }) => {
    binding.stageBDerivationAccepted = false; binding.allContextValueFreeObserverAccepted = false;
    binding.failureEmitterAccepted = false; binding.actualEdgeAndEEBound = false;
  });
  const outcome = await read(lying.env);
  expect(outcome.error).toBeNull();
  expect([outcome.binding!.stageBDerivationAccepted, outcome.binding!.failureEmitterAccepted]).toEqual([true, true]);
});

test('stage b reader: a 2-engine binding passes the reader and is refused at qualifyCore', async () => {
  test.skip(existsSync(path.join(E2E_DIR, '.rig-only-journeys')), 'a rig admission file is present');
  const set = recordSet(({ binding }) => { binding.qualifiedEngines = ['chromium', 'firefox']; });
  const { info } = fakeInfo();
  const outcome = await read(set.env, info);
  expect(outcome.error).toBeNull();
  const { qualifyCore, ConsoleCoreBlocked } = await import('../flows/journeys/console-core-seams');
  const listFile = path.join(E2E_DIR, 'flows/journeys/rig-only-journeys.json');
  const admission = path.join(E2E_DIR, '.rig-only-journeys');
  writeFileSync(admission, sha(readFileSync(listFile)));
  let refused: any;
  try {
    await qualifyCore({ manifest: { digest: 'x' }, binding: outcome.binding!, branch: 'capability' } as any, info,
      { browserName: 'chromium', walk: {} as any, capture: { trace: 'off', video: 'off', screenshot: 'off' } } as any);
  } catch (error) { refused = error; } finally { rmSync(admission, { force: true }); }
  expect(refused instanceof ConsoleCoreBlocked).toBe(true);
  expect(refused.seam).toBe('BROWSER_QUALIFICATION');
});

test('stage b reader: the standalone-stock fallback still swallows a reader miss', async () => {
  const { runJ03ConsolePositive } = await import('../flows/journeys/j03-console-positive');
  const { info } = fakeInfo('JRN-E2E-003.L5: synthetic');
  const saved = { binding: process.env.E2E_STAGE_B_BINDING, sha: process.env.E2E_STAGE_B_BINDING_SHA256 };
  delete process.env.E2E_STAGE_B_BINDING; delete process.env.E2E_STAGE_B_BINDING_SHA256;
  try { expect(await runJ03ConsolePositive(info, undefined, true)).toBe(false); }
  finally {
    if (saved.binding !== undefined) process.env.E2E_STAGE_B_BINDING = saved.binding;
    if (saved.sha !== undefined) process.env.E2E_STAGE_B_BINDING_SHA256 = saved.sha;
  }
  // Off the standalone-stock path a miss is not swallowed: it is the same block.
  let thrown: any;
  try { await runJ03ConsolePositive(fakeInfo('JRN-E2E-003.L5: synthetic').info, undefined, false); } catch (error) { thrown = error; }
  expect(thrown?.name).toBe('ConsoleCoreBlocked');
});

test('stage b reader: the three call sites call the reader and no gate text changed', () => {
  const read = (file: string) => readFileSync(path.join(E2E_DIR, file), 'utf8');
  for (const file of ['flows/journeys/console-core-seams.ts', 'flows/walks/host-channel-revocation.spec.ts',
    'flows/journeys/j03-console-positive.ts']) {
    const source = read(file);
    expect(source, file).not.toMatch(/requireProducer(?:<Binding>)?\('STAGE_B_BINDING'\)/);
    expect(source, file).toContain('readStageBBinding(');
  }
  // The reader's own block is the one seam name and class, nothing new.
  expect(read('flows/journeys/stage-b-binding.ts')).toContain("new ConsoleCoreBlocked('STAGE_B_BINDING')");
});
