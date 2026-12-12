// HR-JRN-02. Read-only, exact-byte LM-708 candidate reader. A pending field is
// not an empty set. Never derive applicability from UI visibility or a 404.
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

export type LM708 = ReturnType<typeof parseLM708>;
export interface StackIdentity {
  tuple: Record<string, unknown>;
  source: Record<string, unknown>;
  approvedParts: string[];
  lm708Digest: string;
}
export const digestBytes = (bytes: string | Buffer) => `sha256:${createHash('sha256').update(bytes).digest('hex')}`;
export const canonical = (value: unknown): string => {
  if (Array.isArray(value)) return `[${value.map(canonical).join(',')}]`;
  if (value && typeof value === 'object') return `{${Object.entries(value).sort(([a], [b]) => a.localeCompare(b))
    .map(([k, v]) => `${JSON.stringify(k)}:${canonical(v)}`).join(',')}}`;
  return JSON.stringify(value);
};

// LM-708/v1 and v2 share these identity fields, evidence wrappers and PENDING records. Unwrap data,
// not instructions or evidence paths; this reader never follows those paths.
function resolved(value: any): any {
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    if (value.status === 'PENDING') return undefined;
    if ('value' in value && 'qualification' in value) {
      if (!['ACCEPTED', 'VERIFIED', 'CERTIFIED', 'OBSERVED'].includes(value.qualification)) return undefined;
      return resolved(value.value);
    }
    const entries = Object.entries(value).map(([k, v]) => [k, resolved(v)]);
    if (entries.some(([, v]) => v === undefined)) return undefined;
    return Object.fromEntries(entries);
  }
  return value;
}
function record(value: unknown, field: string): Record<string, unknown> | undefined {
  if (value === undefined) return undefined;
  if (!value || typeof value !== 'object' || Array.isArray(value) || !Object.keys(value).length)
    throw new Error(`LM-708 ${field} must be a nonempty identity object or PENDING`);
  return value as Record<string, unknown>;
}
function list(value: unknown, field: string): string[] | undefined {
  if (value === undefined) return undefined;
  if (!Array.isArray(value) || value.some(v => typeof v !== 'string' || !v.trim()) || new Set(value).size !== value.length)
    throw new Error(`LM-708 ${field} must be a unique string array or PENDING`);
  return value;
}

export function parseLM708(bytes: string | Buffer, expectedDigest: string) {
  const digest = digestBytes(bytes);
  if (!/^sha256:[a-f0-9]{64}$/.test(expectedDigest) || digest !== expectedDigest)
    throw new Error('LM-708 digest does not match the pinned candidate');
  const raw = JSON.parse(bytes.toString());
  if (!['LM-708/v1', 'LM-708/v2'].includes(raw.schemaVersion)) throw new Error('unsupported LM-708 schema');
  for (const field of ['tuple', 'served', 'admitted', 'source', 'OMEGA_RELEASED_PARTS'])
    if (!(field in raw)) throw new Error(`LM-708 missing ${field}`);
  const tuple = record(resolved(raw.tuple), 'tuple');
  const served = list(resolved(raw.served), 'served');
  const admitted = list(resolved(raw.admitted), 'admitted');
  const approvedParts = list(resolved(raw.OMEGA_RELEASED_PARTS), 'OMEGA_RELEASED_PARTS');
  const source = record(resolved(raw.source), 'source');
  if (served && admitted?.some(surface => !served.includes(surface)))
    throw new Error('LM-708 admitted surface is not served');
  return { digest, tuple, served, admitted, approvedParts, source,
    sourceRecord: raw.source as Record<string, unknown>, contracts: raw.contracts as Record<string, unknown> | undefined };
}

/** Explicit path: never silently advance to a newer candidate. */
export function readLM708(candidatePath: string, expectedDigest: string): LM708 {
  return parseLM708(readFileSync(candidatePath), expectedDigest);
}

/** The runner supplies the actual stack receipt, not a copy constructed from
 * this candidate. Archive runners need no .git metadata in the product tree. */
export function bindLM708(manifest: LM708, stack: StackIdentity) {
  if (!manifest.tuple || !manifest.source || !manifest.served || !manifest.admitted || !manifest.approvedParts)
    throw new Error('LM-708 applicability is PENDING; release binding is unavailable');
  if (manifest.digest !== stack.lm708Digest || canonical(manifest.tuple) !== canonical(stack.tuple) ||
      canonical(manifest.source) !== canonical(stack.source) || canonical([...manifest.approvedParts].sort()) !== canonical([...stack.approvedParts].sort()))
    throw new Error('LM-708 candidate does not identify the actual stack');
}

/** HR-CJ-01 conjunction evaluator. The runner preregisters each named tuple's
 * complete identity, not a boolean claiming it is T-FULL. It must come from the
 * deployment plan; never manufacture it by copying the candidate under test.
 * Runtime flags that are not release parts need their own observed contract;
 * they are deliberately not inferred here. The original single-term reader
 * remains compatible, including its unbound `always` rehearsal semantics. */
export function evaluateApplicability(expression: string, manifest: LM708, stack: StackIdentity,
  tuples: Readonly<Record<string, Record<string, unknown>>>, requiredParts: readonly string[] = []): 'capability' | 'absence' {
  bindLM708(manifest, stack);
  const token = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/;
  if (requiredParts.some(part => !token.test(part)) || new Set(requiredParts).size !== requiredParts.length)
    throw new Error('invalid LM-708 applicability required parts');
  // Evaluate ALL terms before reducing: a false first term must not mask a
  // malformed or unknown second term and turn an unexecutable leg into absence.
  const terms = expression.trim() === 'always' ? [true] : expression.split('&').map(term => {
    const match = /^(tuple|served|admitted|declared|undeclared):([A-Za-z0-9][A-Za-z0-9_.-]*)$/.exec(term.trim());
    if (!match) throw new Error('invalid LM-708 applicability expression');
    const [, kind, value] = match;
    if (kind === 'tuple') {
      if (!Object.hasOwn(tuples, value) || !tuples[value] || !Object.keys(tuples[value]).length)
        throw new Error('unknown LM-708 applicability tuple');
      return canonical(manifest.tuple) === canonical(tuples[value]);
    }
    if (kind === 'declared' || kind === 'undeclared') {
      const declared = manifest.approvedParts!.includes(value);
      return kind === 'declared' ? declared : !declared;
    }
    return manifest[kind as 'served' | 'admitted']!.includes(value);
  });
  return terms.every(Boolean) && requiredParts.every(part => manifest.approvedParts!.includes(part)) ? 'capability' : 'absence';
}

export function applicabilityBranch(appliesWhen: 'always' | `served:${string}` | `admitted:${string}`,
  manifest?: LM708, stack?: StackIdentity): 'capability' | 'absence' {
  // Always legs are executable even when no release candidate can be bound.
  if (appliesWhen === 'always') return 'capability';
  if (!manifest || !stack) throw new Error('LM-708 candidate and actual stack identity are required');
  bindLM708(manifest, stack);
  const match = /^(served|admitted):([^\s:]+)$/.exec(appliesWhen);
  if (!match) throw new Error('invalid LM-708 applicability expression');
  return manifest[match[1] as 'served' | 'admitted']!.includes(match[2]) ? 'capability' : 'absence';
}
