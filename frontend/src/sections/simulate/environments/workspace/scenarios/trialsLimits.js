export const MIN_TRIALS = 1;
export const MAX_TRIALS = 20;
export const MAX_RUNS = 200;

export const TRIALS_COPY = {
  range: `${MIN_TRIALS} to ${MAX_TRIALS} repeats`,
  notWhole: `Use a whole number from ${MIN_TRIALS} to ${MAX_TRIALS}`,
  tooMany: `Up to ${MAX_TRIALS} repeats`,
  tooManyRuns: (scenarios, trials, limit = MAX_RUNS) =>
    `Up to ${limit} runs at once: ${scenarios} × ${trials} is ${scenarios * trials}`,
};

// `limit` is the server's ceiling on calls per run when it says one; MAX_RUNS otherwise.
export const runsProblem = (scenarios, trials, limit) => {
  const ceiling = Number.isInteger(limit) ? limit : MAX_RUNS;
  return scenarios > 0 && scenarios * trials > ceiling
    ? TRIALS_COPY.tooManyRuns(scenarios, trials, ceiling)
    : null;
};

export const trialsProblem = (text, scenarioCount = 0) => {
  const typed = String(text ?? "").trim();
  const value = Number(typed);
  if (!typed || !Number.isInteger(value) || value < MIN_TRIALS)
    return TRIALS_COPY.notWhole;
  if (value > MAX_TRIALS) return TRIALS_COPY.tooMany;
  return runsProblem(scenarioCount, value);
};
