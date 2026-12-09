// J00.L6 (HR-JRN-04): the capability envelope each org and member receives from
// GET /api/capabilities/. Value-free: rows carry capability names and decisions
// only. A withheld capability is asserted from the envelope, never assumed from
// the standalone profile.
export type CapabilityDecision = { allowed: boolean; reason_code?: string | null };
export type CapabilityFeatures = Record<string, CapabilityDecision>;
export interface EnvelopeRow { name: string; present: boolean; allowed: boolean | null; reasonCode: string | null }

// Declared in tfc/capabilities/registry.py (hosted_sandboxes, hosted_deployments) and the Omega
// product gates that mirror them. The first two must be declared and denied with a reason.
export const HOSTED_WITHHELD = ['hosted_sandboxes', 'hosted_deployments', 'omega_sandboxes', 'omega_deployments',
  'omega_part_hosted_sandboxes', 'omega_part_hosted_deployments'] as const;
const MUST_BE_DECLARED: ReadonlySet<string> = new Set(['hosted_sandboxes', 'hosted_deployments']);

export function capabilityEnvelope(features: CapabilityFeatures): EnvelopeRow[] {
  const rows = (names: readonly string[]) => names.map(name => {
    const decision = features[name];
    return { name, present: decision !== undefined, allowed: decision ? decision.allowed === true : null,
      reasonCode: decision && typeof decision.reason_code === 'string' ? decision.reason_code : null };
  });
  const omega = Object.keys(features).filter(name => name.startsWith('omega_') && !HOSTED_WITHHELD.includes(name as never)).sort();
  return [...rows(HOSTED_WITHHELD), ...rows(omega)];
}

export function withheldHostedViolations(rows: readonly EnvelopeRow[]): string[] {
  const violations: string[] = [];
  for (const row of rows) {
    if (!row.present) { if (MUST_BE_DECLARED.has(row.name)) violations.push(`${row.name}:undeclared`); continue; }
    if (row.allowed) violations.push(`${row.name}:admitted`);
    else if (MUST_BE_DECLARED.has(row.name) && !row.reasonCode) violations.push(`${row.name}:no-reason`);
  }
  return violations;
}

/** Every org and member sees the same declared names and decisions: the contract is per deployment,
 * not per tenant. Reason codes may differ by tenant and are not compared. */
export const envelopesAgree = (envelopes: readonly (readonly EnvelopeRow[])[]): boolean => {
  const shape = (rows: readonly EnvelopeRow[]) => JSON.stringify(rows.map(({ name, present, allowed }) => [name, present, allowed]));
  return envelopes.every(rows => shape(rows) === shape(envelopes[0]));
};
