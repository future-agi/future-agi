// The Stage B binding reader for the Console journeys (J03.L5 and J04), one reader for both.
// No producer authors the Stage B derivation yet, so with today's evidence every call throws
// ConsoleCoreBlocked('STAGE_B_BINDING'), the block the hard-coded gate threw before. It admits
// only a digest-bound record set that checks out. No record is authored here.
//
// Inputs, read as seams.ts d5Grant reads E2E_J16_D5_GRANT and its _SHA256 (a path plus its
// pinned digest, never a value): E2E_STAGE_B_BINDING (a `stage-b-binding/v1` JSON file) and
// E2E_STAGE_B_BINDING_SHA256. The file names three records by path and sha256; each is
// re-hashed here. Every *Accepted flag and actualEdgeAndEEBound is COMPUTED from those
// records. A boolean in the file is never read: a file that asserts them and names no
// records is refused. Refusals are constants; nothing here prints a value.
import { createHash } from 'node:crypto';
import { lstatSync, readFileSync, realpathSync } from 'node:fs';
import path from 'node:path';
import type { TestInfo } from '@playwright/test';
import { ConsoleCoreBlocked, STAGE_A, type Binding } from './console-core-seams';

export const STAGE_B_BINDING_SCHEMA = 'stage-b-binding/v1';
export const STAGE_B_DERIVATION_SCHEMA = 'stage-b-derivation/v1';
export const STAGE_B_ACCEPTANCE_SCHEMA = 'stage-b-runtime-acceptance/v1';
const FAILURE_SCHEMA = 'j04-failure-qualification/v1';
const ENGINES = ['chromium', 'firefox', 'webkit'] as const;
const FAILURE_PATHS = ['success', 'assertion-failure', 'goto-timeout', 'setup-failure', 'test-timeout', 'worker-crash'] as const;
const MAX_BYTES = 256 * 1024;
const HEX40 = /^[a-f0-9]{40}$/, HEX64 = /^[a-f0-9]{64}$/;
const sha256 = (bytes: Buffer) => createHash('sha256').update(bytes).digest('hex');
const isObject = (value: unknown): value is Record<string, any> => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const miss = () => new ConsoleCoreBlocked('STAGE_B_BINDING');

/** A regular file whose realpath is the path given, at most 256 KiB (fa-edge-ee-profile.mjs reads files the same way). */
function readRecord(file: unknown, digest: unknown): Record<string, any> {
  if (typeof file !== 'string' || !path.isAbsolute(file) || typeof digest !== 'string' || !HEX64.test(digest)) throw miss();
  const stat = lstatSync(file);
  if (!stat.isFile() || stat.size > MAX_BYTES || realpathSync(file) !== file) throw miss();
  const bytes = readFileSync(file);
  if (bytes.length > MAX_BYTES || sha256(bytes) !== digest) throw miss();
  const parsed: unknown = JSON.parse(bytes.toString('utf8'));
  if (!isObject(parsed)) throw miss();
  return parsed;
}
const reference = (records: unknown, name: string) => {
  if (!isObject(records) || !isObject(records[name])) throw miss();
  return readRecord(records[name].path, records[name].sha256);
};

function deepFreeze<T>(value: T): T {
  if (value && typeof value === 'object' && !Object.isFrozen(value)) {
    Object.freeze(value);
    for (const child of Object.values(value)) deepFreeze(child);
  }
  return value;
}

const bound = new WeakMap<object, Binding>();

function build(runtime: { browserName: string } | undefined, env: NodeJS.ProcessEnv): Binding {
  const file = env.E2E_STAGE_B_BINDING, pinned = env.E2E_STAGE_B_BINDING_SHA256;
  if (!file || !pinned || !runtime) throw miss();
  const b = readRecord(file, pinned);
  if (b.schema !== STAGE_B_BINDING_SCHEMA || b.version !== 1) throw miss();
  if (typeof b.candidateHead !== 'string' || !HEX40.test(b.candidateHead) || typeof b.unionDigest !== 'string' ||
      !HEX64.test(b.unionDigest) || typeof b.phase !== 'string' || b.phase.length === 0) throw miss();
  if (b.stageAExport !== STAGE_A.exportManifest || b.stageABase !== STAGE_A.baseRoot) throw miss();
  if (!(ENGINES as readonly string[]).includes(b.browser) || b.browser !== runtime.browserName) throw miss();
  const handles = b.tenantOrgHandles;
  if (!Array.isArray(handles) || handles.length !== 2 || !handles.every(h => typeof h === 'string' && h !== '') ||
      handles[0] === handles[1]) throw miss();
  if (b.admissionInput === undefined || b.admissionInput === null) throw miss();
  if (typeof b.candidatePath !== 'string' || b.candidatePath === '' || typeof b.expectedDigest !== 'string' ||
      !/^sha256:[a-f0-9]{64}$/.test(b.expectedDigest)) throw miss();
  const stack = b.stack;
  if (!isObject(stack) || !isObject(stack.tuple) || !isObject(stack.source) || typeof stack.lm708Digest !== 'string' ||
      !Array.isArray(stack.approvedParts) || !stack.approvedParts.every((p: unknown) => typeof p === 'string') ||
      !isObject(b.tuples)) throw miss();
  const engines = b.qualifiedEngines;
  if (!Array.isArray(engines) || !engines.every(e => (ENGINES as readonly string[]).includes(e))) throw miss();

  // The three digest-bound records. Each must name this candidate; none is taken on trust.
  const derivation = reference(b.records, 'derivation');
  const acceptance = reference(b.records, 'runtimeAcceptance');
  const failure = reference(b.records, 'failureReceipt');
  const sameCandidate = (record: Record<string, any>) =>
    record.candidateHead === b.candidateHead && record.unionDigest === b.unionDigest;
  const stageBDerivationAccepted = derivation.schema === STAGE_B_DERIVATION_SCHEMA && sameCandidate(derivation) &&
    derivation.phase === b.phase;
  const digests = (record: Record<string, any>) => ['edgeDigest', 'eeDigest', 'observerDigest'].map(k => record[k]);
  const acceptanceBound = acceptance.schema === STAGE_B_ACCEPTANCE_SCHEMA && sameCandidate(acceptance) &&
    digests(derivation).every(d => typeof d === 'string' && HEX64.test(d));
  const actualEdgeAndEEBound = acceptanceBound && derivation.edgeDigest === acceptance.edgeDigest &&
    derivation.eeDigest === acceptance.eeDigest;
  const allContextValueFreeObserverAccepted = acceptanceBound && derivation.observerDigest === acceptance.observerDigest;
  const failureEmitterAccepted = failure.schema === FAILURE_SCHEMA && failure.verdict === 'QUALIFIED' &&
    isObject(failure.engines) && Object.keys(failure.engines).every(e => (ENGINES as readonly string[]).includes(e)) &&
    ENGINES.every(e => {
      const entry = failure.engines[e];
      return isObject(entry) && isObject(entry.paths) && FAILURE_PATHS.every(p => entry.paths[p] === 'pass') &&
        entry.canaryOccurrences === 0 && entry.captureFiles === 0;
    });
  if (!stageBDerivationAccepted || !actualEdgeAndEEBound || !allContextValueFreeObserverAccepted || !failureEmitterAccepted)
    throw miss();

  return deepFreeze<Binding>({
    candidatePath: b.candidatePath, expectedDigest: b.expectedDigest,
    stack: structuredClone(stack) as Binding['stack'], tuples: structuredClone(b.tuples),
    browser: b.browser, phase: b.phase, candidateHead: b.candidateHead, unionDigest: b.unionDigest,
    stageAExport: b.stageAExport, stageABase: b.stageABase,
    stageBDerivationAccepted, qualifiedEngines: [...engines],
    allContextValueFreeObserverAccepted, failureEmitterAccepted, actualEdgeAndEEBound,
    tenantOrgHandles: [handles[0], handles[1]], admissionInput: structuredClone(b.admissionInput),
  });
}

/** The one frozen Binding for this test, or ConsoleCoreBlocked('STAGE_B_BINDING') on any miss. */
export function readStageBBinding(info: Pick<TestInfo, 'title'>, runtime: { browserName: string } | undefined,
  env: NodeJS.ProcessEnv = process.env): Binding {
  const known = bound.get(info);
  if (known) return known;
  let binding: Binding;
  try { binding = build(runtime, env); } catch { throw miss(); }
  bound.set(info, binding);
  return binding;
}
