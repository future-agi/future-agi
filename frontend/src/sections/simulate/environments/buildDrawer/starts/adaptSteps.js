// The steps of adapting a ready environment to an agent, as `AdaptProgress` shows them.

// The fit's steps as the server names them, shown until its first answer arrives.
export const FIT_STEPS = [
  { key: "agent", label: "Reading your agent's tools" },
  { key: "map", label: "Mapping tools" },
  { key: "count", label: "Counting the cases it can measure" },
];

/**
 * The steps in order: the version step, then the fit's.
 * `version`: "running" | "done" | {failed: reason}. `progress`: the server's, or null.
 * `fitRunning`: the fit request is under way. `error`: why the fit failed, if it did.
 *
 * @typedef {{ key: string, label: string, state: string, detail?: string | null }} AdaptStep
 * @param {{
 *   version: string | { failed: string },
 *   progress?: { steps?: AdaptStep[] } | null,
 *   fitRunning: boolean,
 *   error: string | null,
 * }} read
 * @returns {AdaptStep[]}
 */
export function adaptSteps({ version, progress, fitRunning, error }) {
  const versionStep = {
    key: "version",
    label: "Finding the agent's version",
    state: version?.failed ? "failed" : version,
    detail: version?.failed || null,
  };
  const known = new Map(
    (progress?.steps || []).map((step) => [step.key, step]),
  );
  let fit = FIT_STEPS.map((step) => ({
    ...step,
    state: "pending",
    detail: null,
    ...known.get(step.key),
  }));
  // Before the server's first answer, the first of its steps is the one under way.
  if (fitRunning && !fit.some((step) => step.state !== "pending")) {
    fit = fit.map((step, i) =>
      i === 0 ? { ...step, state: "running" } : step,
    );
  }
  // A failure the server never got to record (the request itself failed) falls on the step
  // under way.
  if (error && !fit.some((step) => step.state === "failed")) {
    const at = fit.findIndex(
      (step) => step.state !== "done" && step.state !== "skipped",
    );
    if (at >= 0) fit[at] = { ...fit[at], state: "failed", detail: error };
  }
  return [versionStep, ...fit];
}
