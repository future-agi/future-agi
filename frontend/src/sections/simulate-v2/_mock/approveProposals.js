import { suiteLogPatch } from "./suiteLog";

/**
 * Proposed scenarios joining the environment — "User adds approved
 * revisions to an active suite" (scenarios.md). The Scenarios tab's
 * "Add N to scenarios" and the builder chat's Add button both use it.
 * Blocked drafts never join; the caller says so.
 */
export const approveProposalsPatch = (envState, ids, by) => {
  const want = new Set(ids);
  const rows = (envState?.scenarios || []).filter(
    (r) => want.has(r.id) && r.proposed && !r.blocked,
  );
  if (!rows.length) return { rows, patch: null };
  const ok = new Set(rows.map((r) => r.id));
  const patch = suiteLogPatch(
    envState,
    {
      scenarios: (envState.scenarios || []).map((s) => {
        if (!ok.has(s.id)) return s;
        const { proposed: _p, ...rest } = s;
        return rest;
      }),
    },
    {
      summary: `Added ${rows.length} proposed scenario${rows.length === 1 ? "" : "s"}`,
      by,
    },
  );
  return { rows, patch };
};
