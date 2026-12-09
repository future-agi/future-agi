/**
 * Rule 30: roles, not just ids — the pinned baseline is `Baseline ·
 * current` (else `Baseline`); the page candidate is `Candidate`, the
 * word every other Compare runs surface uses. `Baseline` is never put
 * on another run.
 *
 * @returns {Record<string, string>} `{[runId]: role}`
 */
export function matrixRoles({ baselineId, pinnedId, candId }) {
  const out = {};
  if (!baselineId) return out;
  out[baselineId] = baselineId === pinnedId ? "Baseline · current" : "Baseline";
  if (candId && candId !== baselineId) out[candId] = "Candidate";
  return out;
}
