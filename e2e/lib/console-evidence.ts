// HR-CJ-04/06/13/14: consumer assertions, not product API or storage schemas.
// The overlay supplies readers of the accepted public contracts. No fake run,
// SQL fallback, rounded money, or absence result can qualify a positive journey.
import { createHash } from 'node:crypto';

const digest = (value: string) => createHash('sha256').update(value).digest('hex');
const idFields = ['organizationId', 'workspaceId', 'projectId', 'runId', 'traceId'] as const;
export interface RunIdentity {
  organizationId: string; workspaceId: string; projectId: string; runId: string; traceId: string;
}
export interface ObserveWitness extends RunIdentity { masked: boolean }
export interface ObserveReaders {
  api(): Promise<ObserveWitness>;
  pg(): Promise<ObserveWitness>;
  /** The adapter must issue a real FINAL read, not reuse the API/PG object. */
  clickhouseFinal(): Promise<ObserveWitness>;
  foreign(): Promise<{ status: number; rows: unknown[] }>;
}
function identitiesEqual(expected: RunIdentity, actual: RunIdentity) {
  return idFields.every(k => typeof expected[k] === 'string' && expected[k].length > 0 && actual[k] === expected[k]);
}
export async function verifyRunObserve(expected: RunIdentity, readers: ObserveReaders) {
  const sources = ['api', 'pg', 'clickhouseFinal'] as const;
  for (const source of sources) {
    const row = await readers[source]();
    if (!row || !identitiesEqual(expected, row)) throw new Error('Console Observe identity mismatch');
    if (row.masked !== true) throw new Error('Console Observe masking witness missing');
  }
  const foreign = await readers.foreign();
  if (![403, 404].includes(foreign.status) || !Array.isArray(foreign.rows) || foreign.rows.length !== 0) {
    throw new Error('Console Observe foreign read was not refused');
  }
  return { passed: true as const, releaseAccepted: false as const, sources,
    identityDigest: digest(JSON.stringify(idFields.map(k => expected[k]))) };
}

/** An explicit harness evidence exchange, not an LM-708 extension. The trusted
 * caller pins the prerequisite receipt bytes independently before the run. */
export interface PrerequisiteInput { bytes: string; digest: string; journey: string; leg: string }
export function verifyPrerequisites(inputs: PrerequisiteInput[], lm708Digest: string) {
  if (!/^[a-f0-9]{64}$/.test(lm708Digest) || inputs.length === 0) throw new Error('Console prerequisite missing');
  const identities = new Set<string>();
  for (const input of inputs) {
    if (!/^[a-f0-9]{64}$/.test(input.digest) || digest(input.bytes) !== input.digest) throw new Error('Console prerequisite digest mismatch');
    let receipt;
    try { receipt = JSON.parse(input.bytes); } catch { throw new Error('Console prerequisite JSON malformed'); }
    const identity = `${input.journey}/${input.leg}`;
    if (!/^J[0-9]{2}$/.test(input.journey) || !/^[A-Za-z0-9.-]+$/.test(input.leg) || identities.has(identity) ||
        receipt?.schema !== 'HR-CJ-prerequisite/v1' || receipt.journey !== input.journey || receipt.leg !== input.leg ||
        receipt.lm708Digest !== lm708Digest || receipt.passed !== true || receipt.releaseAccepted !== true) {
      throw new Error('Console prerequisite identity or qualification mismatch');
    }
    identities.add(identity);
  }
  return { passed: true as const, count: inputs.length, lm708Digest, receiptDigests: inputs.map(i => i.digest) };
}

export interface RunCharge extends RunIdentity { keyId: string; requestId: string; costMicros: string }
export interface DebitRow extends RunCharge { entryId: string; kind: 'debit' }
const chargeFields = [...idFields, 'keyId', 'requestId', 'costMicros'] as const;
function integerMicros(value: unknown): value is string { return typeof value === 'string' && /^(0|[1-9][0-9]*)$/.test(value); }
export function verifyRunDebit(expected: RunCharge, before: DebitRow[], after: DebitRow[], requests: RunCharge[]) {
  if (!integerMicros(expected.costMicros)) throw new Error('Console debit needs integer micro-units');
  const sameCharge = (row: RunCharge) => chargeFields.every(k => typeof expected[k] === 'string' && expected[k].length > 0 && row[k] === expected[k]);
  if (requests.length !== 1 || !sameCharge(requests[0])) throw new Error('Console request correlation mismatch');
  const prior = new Map(before.map(r => [r.entryId, r]));
  const current = new Map(after.map(r => [r.entryId, r]));
  if (prior.size !== before.length || current.size !== after.length || before.some(row =>
    JSON.stringify(current.get(row.entryId)) !== JSON.stringify(row))) throw new Error('Console debit history changed');
  const added = after.filter(row => !prior.has(row.entryId));
  if (added.length !== 1 || !added[0].entryId || added[0].kind !== 'debit' || !sameCharge(added[0])) {
    throw new Error('Console debit correlation mismatch');
  }
  return { passed: true as const, releaseAccepted: false as const, costMicros: expected.costMicros,
    entryDigest: digest(added[0].entryId), requestDigest: digest(expected.requestId) };
}
