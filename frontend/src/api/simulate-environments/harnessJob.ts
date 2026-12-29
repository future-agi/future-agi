// The stage strings we branch on by name. "completed" is the successful outcome;
// "failed"/"canceled" are the terminal-failure outcomes (they are not members of
// `stages`, which only holds pipeline positions). Kept as one enum so callers
// stop hardcoding these literals.
export const HARNESS_STAGE = {
  QUEUED: "queued",
  WAITING_FOR_CAPACITY: "waiting_for_capacity",
  AWAITING_USER_INPUT: "awaiting_user_input",
  RUNNING: "running",
  FINALIZING: "finalizing",
  CLEANING_UP: "cleaning_up",
  CANCELLING: "cancelling",
  COMPLETED: "completed",
  FAILED: "failed",
  CANCELED: "canceled",
};

export const terminalStages = new Set<string | null | undefined>([
  HARNESS_STAGE.COMPLETED,
  HARNESS_STAGE.FAILED,
  HARNESS_STAGE.CANCELED,
]);

// The ordered pipeline, by when the runner reaches each stage rather than by the declaration
// order of HarnessStage in the ALK wheel (fi/alk/harness/job.py): validating_environment runs
// after the scenarios exist, because it proves their reference solutions. In enum order the
// checklist rewinds. Same divergence as cleaning_up and uploading_artifacts below.
// "failed" and "canceled" are outcomes rather than positions, so they stay out: a stage
// missing from this list indexes to -1, which strands the checklist showing nothing reached
// and pins the progress bar at its 2% floor.
export const stages = [
  "queued",
  "acquiring_source",
  "understanding_agent",
  "capturing_site",
  "classifying_site",
  "compiling_replay",
  "generating_environment",
  "building_environment",
  "generating_data",
  "generating_scenarios",
  "validating_environment",
  "validating_scenarios",
  "connecting_agent",
  "running",
  "grading",
  "uploading_artifacts",
  "cleaning_up",
  "completed",
];

// ALK reports events against a coarser vocabulary than the checklist shows: one "environment"
// event covers four UI stages. Six stages (building/validating environment, generating data,
// validating scenarios, connecting agent, grading) are never emitted at all, so they can only
// be credited through the group they belong to.
// `validating_environment` is grouped with scenarios, not environment: its failures name
// scenarios, and grouping it under environment sends the working tab backwards mid-run.
const EVENT_STAGE_GROUPS: Record<string, string[]> = {
  understand: ["understanding_agent"],
  capturing_site: ["capturing_site"],
  classifying_site: ["classifying_site"],
  compiling_replay: ["compiling_replay"],
  environment: [
    "generating_environment",
    "building_environment",
    "generating_data",
  ],
  scenarios: [
    "generating_scenarios",
    "validating_environment",
    "validating_scenarios",
  ],
  calls: ["connecting_agent", "running", "grading"],
  cleaning_up: ["cleaning_up"],
  uploading_artifacts: ["uploading_artifacts"],
  completed: ["completed"],
};

// Stages that always precede any emitted event: reaching any stage at all means the job was
// queued and its source acquired, though neither is ever reported.
const IMPLIED_STAGES = ["queued", "acquiring_source"];

interface JobEvent {
  type?: string;
  payload?: { stage?: string } | null;
}

interface JobStatus {
  stage?: string | null;
  failure?: { stage?: string | null } | null;
}

interface NamedJob {
  metadata?: { agent_name?: string; name?: string } | null;
  source?: { repository?: string | null } | null;
}

// A cancel names no stage, unlike a failure, so reconstruct how far the run got from its
// events. Credit is given only for groups actually observed completing, never inferred from
// a stage's position in the list, because the runner does not emit in list order (it emits
// cleaning_up before uploading_artifacts, the reverse of the declared enum).
export const canceledProgress = (events: JobEvent[] = []) => {
  const done = new Set<string>();
  const completedGroups = new Set<string>();
  let lastStarted: string | null = null;
  let sawAny = false;

  for (const event of events) {
    const group = event?.payload?.stage;
    if (!group || !EVENT_STAGE_GROUPS[group]) continue;
    sawAny = true;
    if (event.type?.endsWith(".completed")) {
      completedGroups.add(group);
    } else if (event.type?.endsWith(".started")) {
      lastStarted = group;
    }
  }

  if (!sawAny) return { doneStages: done, stoppedAt: -1 };

  IMPLIED_STAGES.forEach((stage) => done.add(stage));
  completedGroups.forEach((group) => {
    EVENT_STAGE_GROUPS[group].forEach((stage) => done.add(stage));
  });

  // The run stopped inside the last group that started and never reported completing.
  const stalled =
    lastStarted && !completedGroups.has(lastStarted) ? lastStarted : null;
  const stoppedAt = stalled
    ? stages.indexOf(EVENT_STAGE_GROUPS[stalled][0])
    : -1;
  if (stoppedAt >= 0) done.delete(stages[stoppedAt]);

  return { doneStages: done, stoppedAt };
};

// How many stages the run has finished. The current stage is not one of them, so this is the
// index, and a completed run has finished all of them.
export const completedStageCount = (
  status?: JobStatus | null,
  events: JobEvent[] = [],
) => {
  if (status?.stage === "completed") return stages.length;
  // "failed" and "canceled" are not members of the stage list, so indexing on them reports
  // nothing finished, even though the stepper knows better. Use the same anchors it does.
  if (status?.stage === "failed") {
    const failedIndex = stages.indexOf(status.failure?.stage ?? "");
    return failedIndex < 0 ? 0 : failedIndex;
  }
  if (status?.stage === "canceled") {
    const { stoppedAt } = canceledProgress(events);
    return stoppedAt < 0 ? 0 : stoppedAt;
  }
  const index = stages.indexOf(status?.stage ?? "");
  return index < 0 ? 0 : index;
};

// Authoring writes `metadata.name`, older jobs `metadata.agent_name`. Never fall back to the
// job id: it reads as a name and search cannot match it. Callers whose slot cannot be blank
// pass their own fallback.
export const environmentName = (
  job?: NamedJob | null,
  fallback: string = "\u2014",
): string => {
  const metadata = job?.metadata || {};
  if (metadata.agent_name) return metadata.agent_name;
  if (metadata.name) return metadata.name;
  // Fall back to the source repo name (always present for github sources) so
  // environments submitted without an explicit metadata.name (older jobs, API
  // callers) read as a human name instead of a bare dash.
  const repository = job?.source?.repository;
  if (repository) {
    const repoName = String(repository).split("/").filter(Boolean).pop();
    if (repoName) return repoName;
  }
  return fallback;
};

// Stage names as a person would say them. `readable` de-snake-cases anything not listed,
// which is right for field names but produces "Running" and "Grading" for stages that are
// really "Running scenarios" and "Grading results".
const STAGE_LABELS: Record<string, string> = {
  acquiring_source: "Preparing source",
  capturing_site: "Capturing website",
  classifying_site: "Classifying capture",
  compiling_replay: "Compiling offline replay",
  running: "Running scenarios",
  grading: "Grading results",
};

export const readable = (value: string = ""): string =>
  STAGE_LABELS[value] ||
  value.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
