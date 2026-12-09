import { createHash } from 'node:crypto';
import { createSandboxAsOwner, foreignAttempts, runForeignAttempts, allRefused, evidenceOf, SANDBOX_ROOT,
  type SandboxSend, type ForeignActor } from './ee-sandbox-actors';
import { EeSandboxEngineReader, EngineBlocked, EngineReadError, compareIntact, hostDocker, type DockerRun,
  type EngineSnapshot } from './ee-sandbox-engine-reader';

import { rigOnlyJourneyAdmission, type RigOnlyAdmission } from '../flows/journeys/publication-contract';

// J03.L7 present branch. Its applies_when is split at the leg: the `env:selfhost-rig` term is answered
// here from the rig-only admission (publication-contract.ts rigOnlyJourneyAdmission, never the publication
// shortcut), and every other term goes, unchanged and as their own conjunction, to the spec's LM-708
// evaluator (console-core-seams.ts coreApplicability). The branch opens only when both say yes. No
// environment switch opens it. On an admitted rig run an unevaluable applies_when fails the leg BLOCKED;
// on any other run an absent, PENDING or unevaluable answer leaves the spec's gate and absent path as before.

/** The leg's applies_when, byte for byte (two-tenant-isolation.spec.ts J03.L7). */
export const L7_APPLIES_WHEN = 'served:ee-sandbox-engine & env:selfhost-rig';
/** The spec file, relative to e2e/, that a rig-only admission must list for `env:selfhost-rig` to be TRUE. */
export const L7_SPEC_FILE = 'flows/journeys/two-tenant-isolation.spec.ts';

/** The spec's applies_when evaluator: `capability` or `absence`, or it throws when it cannot evaluate. */
export type ApplicabilityEvaluator = (expression: string) => Promise<{ branch: 'capability' | 'absence' }>;
/** The rig-only admission predicate; injected so tests use fakes. */
export type RigAdmission = () => RigOnlyAdmission;
const realAdmission: RigAdmission = () => rigOnlyJourneyAdmission();

/** `env:selfhost-rig`: TRUE iff the rig-only admission is admitted AND lists the two-tenant spec. */
export function selfhostRigAdmitted(admission: RigAdmission = realAdmission): boolean {
  const answer = admission();
  return answer.admitted && answer.entries.some(entry => entry.file === L7_SPEC_FILE);
}

/** Why an applies_when is unevaluable: a fixed code, never a term, expression or evaluator message. */
export type UnevaluableCause = 'unknown_env_term' | 'lm708_evidence';
export type LegApplicability =
  | { admitted: boolean; outcome: 'capability' | 'absence' }
  | { admitted: boolean; outcome: 'unevaluable'; cause: UnevaluableCause };

/** Evaluates an applies_when whose terms are joined by `&`. Any env term other than `env:selfhost-rig` is
 * `unknown_env_term`; an evaluator that throws or answers neither branch is `lm708_evidence`; with both,
 * `unknown_env_term`. Every term is evaluated before reducing. */
export async function evaluateLegApplicability(expression: string, evaluate: ApplicabilityEvaluator,
  admission: RigAdmission = realAdmission): Promise<LegApplicability> {
  const admitted = selfhostRigAdmitted(admission);
  const terms = expression.split('&').map(term => term.trim());
  const envTerms = terms.filter(term => term.startsWith('env:'));
  const rest = terms.filter(term => !term.startsWith('env:'));
  const unknownEnv = envTerms.some(term => term !== 'env:selfhost-rig');
  let branch: unknown = 'capability';
  let evidence = true;
  if (rest.length) {
    try { branch = (await evaluate(rest.join(' & ')))?.branch; } catch { evidence = false; }
    if (branch !== 'capability' && branch !== 'absence') evidence = false;
  }
  if (unknownEnv) return { admitted, outcome: 'unevaluable', cause: 'unknown_env_term' };
  if (!evidence) return { admitted, outcome: 'unevaluable', cause: 'lm708_evidence' };
  const envTrue = envTerms.every(() => admitted);
  return { admitted, outcome: envTrue && branch === 'capability' ? 'capability' : 'absence' };
}

export type L7Answer = { present: boolean; reason: 'ABSENCE' | 'APPLICABILITY_UNEVALUABLE' | 'NOT_L7' | null };

/** The leg decision for any applies_when: on an admitted rig run an unevaluable one fails BLOCKED with a
 * fixed reason code (value-free), never absent or skipped; otherwise the answer is returned. */
export async function legPresentApplies(appliesWhen: string, evaluate: ApplicabilityEvaluator,
  admission: RigAdmission = realAdmission): Promise<L7Answer> {
  const answer = await evaluateLegApplicability(appliesWhen, evaluate, admission);
  if (answer.outcome === 'unevaluable') {
    if (answer.admitted) throw new Error(`BLOCKED: L7 applicability APPLICABILITY_UNEVALUABLE:${answer.cause}`);
    return { present: false, reason: 'APPLICABILITY_UNEVALUABLE' };
  }
  return answer.outcome === 'capability' ? { present: true, reason: null } : { present: false, reason: 'ABSENCE' };
}

export async function l7PresentApplies(appliesWhen: string, evaluate: ApplicabilityEvaluator,
  admission: RigAdmission = realAdmission): Promise<L7Answer> {
  if (appliesWhen !== L7_APPLIES_WHEN) return { present: false, reason: 'NOT_L7' };
  return legPresentApplies(appliesWhen, evaluate, admission);
}

/** A's EE tenant digest, EE's exact formula (packages/server/src/workspace/sandboxes-store.ts):
 *  sha256(`${organizationId}\u0000${workspaceId}`), lowercase hex, first 32 characters. A claimed container's
 *  name carries its first 8. */
export function eeTenantDigest(organizationId: string, workspaceId: string): string {
  return createHash('sha256').update(`${organizationId}\u0000${workspaceId}`).digest('hex').slice(0, 32);
}

/** The part of A's ScopeActor (scope-actors.ts) the tenant digest is computed from. */
export interface TenantScope { organizationId: string; workspaceId: string }

export interface L7Context<A> {
  send: SandboxSend; owner: A & TenantScope; foreign: ForeignActor<A>[]; suffix: string;
  /** Soft assertion and attachment hooks of the running test. */
  softTrue: (condition: boolean, message: string) => void;
  attach: (name: string, body: string) => Promise<void>;
  docker?: DockerRun;
}

export async function runL7Present<A>(ctx: L7Context<A>): Promise<{ refused: boolean; intact: boolean }> {
  const reader = new EeSandboxEngineReader(ctx.docker ?? hostDocker);
  // Lets the reader find A's container by EE's claim name when the warm pool started it (no id label).
  const tenantDigest = eeTenantDigest(ctx.owner.organizationId, ctx.owner.workspaceId);
  const created = await createSandboxAsOwner(ctx.send, ctx.owner, { name: `e2e-j03-l7-${ctx.suffix}` });
  let intact = true;
  try {
    let baseline: EngineSnapshot;
    try {
      baseline = reader.read(created.sandboxId, created.markerPath, tenantDigest);
    } catch (error) {
      // Served (the evaluator said so) but not readable: the leg fails BLOCKED, never skips or passes.
      if (error instanceof EngineBlocked) throw new Error(`BLOCKED: L7 sandbox engine ${error.reason}`);
      throw error;
    }
    ctx.softTrue(baseline.running, 'L7 A sandbox container is running at baseline');
    ctx.softTrue(baseline.markerSha256 === created.markerSha256, 'L7 engine marker equals the marker A wrote');
    const reads: Array<{ actor: string; verb: string; intact: boolean; differences: string[] }> = [];
    const rows = await runForeignAttempts(ctx.send, ctx.foreign, foreignAttempts(created.sandboxId, created.markerPath),
      async row => {
        let result: { intact: boolean; differences: string[] };
        try {
          result = compareIntact(baseline, reader.read(created.sandboxId, created.markerPath, tenantDigest));
        } catch (error) {
          // A's container gone, relabelled or unreadable after a foreign attempt is a change, reported by reason.
          if (!(error instanceof EngineReadError)) throw error;
          result = { intact: false, differences: [`engine:${error instanceof EngineBlocked ? error.reason : 'READ_FAILED'}`] };
        }
        intact = intact && result.intact;
        reads.push({ actor: row.actor, verb: row.verb, ...result });
        ctx.softTrue(result.intact, `L7 A sandbox intact after ${row.actor} ${row.verb} (${result.differences.join(',') || 'no difference'})`);
      }, created.sandboxId);
    const refused = allRefused(rows);
    ctx.softTrue(refused, 'L7 every foreign attempt is 403/404 (a list must not show the sandbox)');
    await ctx.attach('j03-l7-attempts', JSON.stringify({ ...evidenceOf(created.sandboxId, rows), engineReads: reads }));
    return { refused, intact };
  } finally {
    // Cleanup as A, after the last engine read; a failure here is reported, not hidden.
    const removed = await ctx.send(ctx.owner, 'DELETE', `${SANDBOX_ROOT}/${encodeURIComponent(created.sandboxId)}`);
    ctx.softTrue(removed.status >= 200 && removed.status < 300, 'L7 cleanup deleted A sandbox as A');
  }
}
