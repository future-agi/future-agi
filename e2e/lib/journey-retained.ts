// J03.L8 (HR-JRN-15): the retained two-org fixture and the replay comparison. Phase one seeds actors and records
// their identities here; after a restart or a replacement the rig replays against the SAME organizations by
// signing the same users in again, instead of provisioning fresh ones. The file holds synthetic test passwords:
// the rig keeps it outside every evidence path, and only retainedDigest (identities, no passwords) is attached.
import { createHash } from 'node:crypto';

export interface RetainedActor { label: string; email: string; password: string; organizationId: string; workspaceId: string }
export interface RetainedFixture {
  schema: 'journey-retained/v1';
  sourceDigest: string;
  contractDigest: string;
  actors: RetainedActor[];
  /** Identifiers of what the first run seeded (dataset, cell, MCP server, virtual server ...); no secrets. */
  seeds: Record<string, string>;
}

const DIGEST = /^sha256:[0-9a-f]{64}$/;
const invalid = (): never => { throw new Error('invalid retained fixture (values withheld)'); };

export function serializeRetained(fixture: RetainedFixture): string {
  return `${JSON.stringify(fixture)}\n`;
}

export function parseRetained(raw: string): RetainedFixture {
  let value: any;
  try { value = JSON.parse(raw); } catch { return invalid(); }
  if (value?.schema !== 'journey-retained/v1') return invalid();
  if (!DIGEST.test(value.sourceDigest ?? '') || !DIGEST.test(value.contractDigest ?? '')) return invalid();
  if (!Array.isArray(value.actors) || value.actors.length === 0) return invalid();
  for (const a of value.actors) {
    for (const field of ['label', 'email', 'password', 'organizationId', 'workspaceId']) {
      if (typeof a?.[field] !== 'string' || a[field] === '') return invalid();
    }
  }
  const seeds = value.seeds;
  if (seeds === null || typeof seeds !== 'object' || Object.values(seeds).some(v => typeof v !== 'string')) return invalid();
  return value as RetainedFixture;
}

/** Identities and seed ids bound to the digests; passwords never enter it. */
export function retainedDigest(fixture: RetainedFixture): string {
  const identity = { sourceDigest: fixture.sourceDigest, contractDigest: fixture.contractDigest,
    actors: fixture.actors.map(a => ({ label: a.label, organizationId: a.organizationId, workspaceId: a.workspaceId })),
    seeds: Object.fromEntries(Object.entries(fixture.seeds).sort(([a], [b]) => a.localeCompare(b))) };
  return `sha256:${createHash('sha256').update(JSON.stringify(identity)).digest('hex')}`;
}

export interface LegResult { leg: string; attempts: Array<{ name: string; status: number | null; unchanged: boolean }> }

/** The replay against the baseline: every expected leg present on both sides, the same statuses, and org A
 * unchanged after every attempt. */
export function compareReplay(baseline: readonly LegResult[], replay: readonly LegResult[], legs: readonly string[]):
  { identical: boolean; problems: string[] } {
  const problems: string[] = [];
  for (const leg of legs) {
    const was = baseline.find(r => r.leg === leg);
    const now = replay.find(r => r.leg === leg);
    if (!was) problems.push(`${leg}: missing from baseline`);
    if (!now) problems.push(`${leg}: missing from replay`);
    if (!was || !now) continue;
    if (now.attempts.some(a => !a.unchanged)) problems.push(`${leg}: A changed after a B attempt`);
    const shape = (r: LegResult) => JSON.stringify(r.attempts.map(a => [a.name, a.status]));
    if (shape(was) !== shape(now)) problems.push(`${leg}: results differ from baseline`);
  }
  return { identical: problems.length === 0, problems };
}
