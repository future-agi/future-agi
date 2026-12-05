/*
  RL on an imported public benchmark (T26). A benchmark is a locked release
  graded by its own grader, not by our pass rules. A test-only benchmark
  scores agents and never trains them, so it has no RL training; one with a
  train split (τ-bench Retail) trains like any locked release.
*/
import { catalogueOfEnv } from "./catalogue";

export const BENCH_TEST_ONLY = "Test only · scores agents, never trains them";

/** { name, grader, pin, testOnly } for an environment from a public benchmark, else null. */
export const benchGraderOf = (env) => {
  const entry = env ? catalogueOfEnv(env) : null;
  if (!entry?.benchmark) return null;
  const b = entry.benchmark;
  return {
    name: b.name,
    grader: b.grader || `${b.name}'s own grader`,
    pin: b.pin || null,
    testOnly: !!entry.release?.testOnly,
  };
};
