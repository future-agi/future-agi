/*
  "How grading works": one sample attempt from a train scenario, followed from
  the pass rules to the grade to what the trainer gets. Pass or fail only:
  1, 0, or no reward when the attempt was not scored.
*/
import { subGoalCatalogOf, subGoalsOfScenario } from "./envModel";
import { rewardLabelOf, splitOf } from "./release";
import { scenarioTitle } from "./scenarios";

export const GRADING_SAMPLES = [
  { id: "pass", label: "A pass" },
  { id: "fail", label: "A fail" },
  { id: "unscored", label: "Not scored" },
];

export const CHECKS_STAY_ON_OUR_SIDE =
  "Checks, judge criteria and reference answers stay on our side.";

/**
 * The sample: { title, rules: [{ id, text, by, state }], grade, reward,
 * rewardVersion }. `state` is "held" | "failed" | "unchecked"; `by` is
 * "Code" | "AI judge". A pass has every rule held; a fail has the first
 * critical rule failed; an attempt that was not scored checked nothing.
 * Null when there is no train scenario with pass rules.
 */
export const gradingSampleOf = (env, envState, mode = "pass") => {
  const rows = envState?.scenarios || [];
  const train = splitOf(envState).train;
  const row = train
    .map((id) => rows.find((r) => r.id === id))
    .find((r) => r && subGoalsOfScenario(r, env, envState).length);
  if (!row) return null;
  const catalog = new Map(
    subGoalCatalogOf(env, envState).map((g) => [g.id, g]),
  );
  const goals = subGoalsOfScenario(row, env, envState);
  const failedId =
    mode === "fail"
      ? (goals.find((g) => g.mark === "critical") || goals[0]).id
      : null;
  const rules = goals.map((g) => ({
    id: g.id,
    text: g.text,
    by: catalog.get(g.id)?.kind === "judged" ? "AI judge" : "Code",
    state:
      mode === "unscored" ? "unchecked" : g.id === failedId ? "failed" : "held",
  }));
  return {
    title: scenarioTitle(row.title) || row.name || row.task || row.id,
    rules,
    grade: mode === "pass" ? "Pass" : mode === "fail" ? "Fail" : "Not scored",
    reward: mode === "pass" ? 1 : mode === "fail" ? 0 : null,
    rewardVersion: rewardLabelOf(envState?.lockedRelease?.rewardVersion),
  };
};
