// A trial's outcome as a call row's status reads it (mapCallRow's rule).
const statusOf = (outcome) =>
  outcome === "inconclusive" || outcome == null ? "unmeasured" : outcome;

/**
 * The open call's scenario's trials, in trial order. A scenario row carries
 * every trial, loaded or not, so a trial opened from it finds its siblings
 * there. Otherwise only rows the run table has loaded are known; a
 * scenario's other trials on another page are not listed.
 */
export const trialsOf = (rows, task) => {
  if (!task) return [];
  const owner = task.trials?.length
    ? task
    : (rows || []).find((one) =>
        one.trials?.some((trial) => trial.callId === task.id),
      );
  if (owner) {
    return owner.trials.map(({ callId, trialIndex, outcome }) => ({
      id: callId,
      trialIndex,
      status: statusOf(outcome),
      // A scenario row is its first trial's call row, so only that trial's failure is known.
      ...(callId === owner.id &&
        owner.failureCode && { failureCode: owner.failureCode }),
    }));
  }
  const scenarioOf = (one) => one.sourceScenarioKey ?? one.sourceScenario;
  const scenario = scenarioOf(task);
  if (scenario == null) return [];
  return (rows || [])
    .filter((one) => scenarioOf(one) === scenario && one.trialIndex != null)
    .sort((a, b) => a.trialIndex - b.trialIndex)
    .map(({ id, trialIndex, status, failureCode }) => ({
      id,
      trialIndex,
      status,
      ...(failureCode && { failureCode }),
    }));
};
