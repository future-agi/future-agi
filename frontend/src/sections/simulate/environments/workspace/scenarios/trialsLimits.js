import { useCapabilities } from "src/hooks/useCapabilities";

export const MIN_TRIALS = 1;
export const MAX_TRIALS = 20;

export const TRIALS_COPY = {
  range: `${MIN_TRIALS} to ${MAX_TRIALS} repeats`,
  notWhole: `Use a whole number from ${MIN_TRIALS} to ${MAX_TRIALS}`,
  tooMany: `Up to ${MAX_TRIALS} repeats`,
  tooManyRuns: (scenarios, trials, maxRuns) =>
    `A run allows up to ${maxRuns.toLocaleString("en-US")} calls; ${scenarios} × ${trials} is ${(scenarios * trials).toLocaleString("en-US")}. Select fewer scenarios or lower the repeats.`,
};

export const useMaxRuns = () =>
  useCapabilities().data?.run_limits?.max_executions_per_run;

export const runsProblem = (scenarios, trials, maxRuns) =>
  Number.isInteger(maxRuns) && scenarios > 0 && scenarios * trials > maxRuns
    ? TRIALS_COPY.tooManyRuns(scenarios, trials, maxRuns)
    : null;

export const trialsProblem = (text, scenarioCount = 0, maxRuns = undefined) => {
  const typed = String(text ?? "").trim();
  const value = Number(typed);
  if (!typed || !Number.isInteger(value) || value < MIN_TRIALS)
    return TRIALS_COPY.notWhole;
  if (value > MAX_TRIALS) return TRIALS_COPY.tooMany;
  return runsProblem(scenarioCount, value, maxRuns);
};

// A flaky scenario runs again with more trials, so each settles as passed or failed.
export const flakyTrialsOf = (runTrials) =>
  Math.min(MAX_TRIALS, Math.max(5, (runTrials || 1) + 2));
