export const MIN_TRIALS = 1;
export const MAX_TRIALS = 20;
// The server's default ceiling, used until it says its own.
export const MAX_RUNS = 1000;

export const TRIALS_COPY = {
  range: `${MIN_TRIALS} to ${MAX_TRIALS} repeats`,
  notWhole: `Use a whole number from ${MIN_TRIALS} to ${MAX_TRIALS}`,
  tooMany: `Up to ${MAX_TRIALS} repeats`,
  tooManyRuns: (scenarios, trials, max = MAX_RUNS) =>
    `Up to ${max} runs at once: ${scenarios} × ${trials} is ${scenarios * trials}`,
};

export const runsProblem = (scenarios, trials, max = MAX_RUNS) =>
  scenarios > 0 && scenarios * trials > max
    ? TRIALS_COPY.tooManyRuns(scenarios, trials, max)
    : null;

export const trialsProblem = (text, scenarioCount = 0, maxRuns = MAX_RUNS) => {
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
