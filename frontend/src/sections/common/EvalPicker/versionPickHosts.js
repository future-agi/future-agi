import { isSurfaceShown } from "src/launch/launchSwitch";

// What the picker's version choice does on each host:
// - "pick": the host saves the picked version and runs it (the dataset,
//   experiment, optimization, task, simulation and agent step drawers);
// - "default only": the host runs the evaluation's current settings whatever
//   is picked (the prompt workbench, whose runs read no picked version), so
//   the choice names no version and cannot be changed.
// Any other source shows no version choice.
export const VERSION_CHOICE_BY_SOURCE = Object.freeze({
  dataset: "pick",
  experiment: "pick",
  "run-optimization": "pick",
  task: "pick",
  simulation: "pick",
  "create-simulate": "pick",
  "agent-playground": "pick",
  workbench: "default only",
});

// Shown beside a version choice that cannot be changed.
export const DEFAULT_VERSION_RUNS_LINE =
  "A version can't be chosen here. This evaluation runs with its current settings.";

// An experiment's new binding leaves the pick out of its save while the new
// experiment pages are off (classicExperimentEvalSelection in
// src/launch/experimentExecutionPin.js), so there it offers no choice unless
// an existing binding is edited. A task runs a composite evaluation from its
// children, each with its own version, so a composite offers none there.
export function versionChoiceFor(
  source,
  { editingBinding = false, isComposite = false } = {},
) {
  if (source === "experiment" && !editingBinding && !isSurfaceShown("exp.new"))
    return null;
  if (source === "task" && isComposite) return "default only";
  return VERSION_CHOICE_BY_SOURCE[source] ?? null;
}
