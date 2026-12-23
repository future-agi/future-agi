export const RUN_DIALOG_COPY = {
  trialsLockedByBenchmark: "Locked by benchmark release",
  seed: "Seed (optional)",
  seedNew: "New seed",
  edit: "Edit",
  done: "Done",
  default: "default",
  none: "None yet",
  loading: "Loading versions…",
  loadError: "Couldn't load the versions. Try again before starting the run.",
  disabled: "Versioning is switched off, so the run uses the current versions.",
  checking: "Checking these versions and what the run would block…",
  planError:
    "Couldn't check these versions and what the run would block. The run can still start; a blocked one is refused.",
  retryPlan: "Try again",
  refused: "These versions can't run.",
  // Refusals whose words are ours, by code; any other shows the server's.
  errors: {
    pair_validating:
      "These versions are being checked together. Run them once the check ends.",
    pair_failed:
      "These versions failed their check together. Fix them and check again.",
    run_limit_over_policy:
      "Run limit exceeds the workspace maximum credits per run.",
    run_limit_unpriced:
      "No price is set for this simulation, so a credit limit cannot be enforced.",
    run_limit_unavailable:
      "Run credit limits are only available with cloud billing.",
  },
  acceptVersions: "Use these versions",
  rerunFallback:
    "That run's versions can't run now. Use the current defaults instead?",
  rerunAgentFallback:
    "That run's agent version can't run now. Use the current default agent instead?",
  allScenarios: (n: number, suite: string) =>
    n === 1
      ? `Runs the 1 scenario in ${suite}.`
      : `Runs all ${n} scenarios in ${suite}.`,
  allCurrentScenarios: (suite: string) => `Runs all scenarios in ${suite}.`,
  emptySuite: (suite: string) => `${suite} has no scenarios to run.`,
  selectedScenarios: (n: number) =>
    `Runs ${n} selected scenario${n === 1 ? "" : "s"}.`,
  membersError: "Couldn't load the scenarios in this version.",
  // Starts the pick again from every scenario of the picked version.
  pickAll: "Select all scenarios",
  tooManyLeftOut: (n: number) =>
    `Over ${n} left out. Clear the list and tick the ones to run instead.`,
  trials: (n: number) => `${n} repeat${n === 1 ? "" : "s"} each.`,
  // The train or test split of the picked versions' lock.
  split: {
    label: "Split",
    all: "All scenarios",
    option: (split: string, n?: number) =>
      `${split === "train" ? "Train" : "Test"} split · ${n} scenario${n === 1 ? "" : "s"}`,
    line: (split: string, n: number, lockedVersion: string) =>
      `Runs the ${split} split of lock ${lockedVersion}: ${n} scenario${n === 1 ? "" : "s"}.`,
    empty: (split: string) => `The ${split} split has no scenarios to run.`,
    loadError: (split: string) =>
      `Couldn't load the scenarios in the ${split} split.`,
    // Under the locked list: why it can't change, and the user's own picks it sets aside.
    locked: (split: string, picks: number) =>
      picks
        ? `Only the ${split} split's scenarios run, so this list is locked and your ${picks} picked scenario${picks === 1 ? " isn't" : "s aren't"} used. Pick All scenarios to choose them again.`
        : `Only the ${split} split's scenarios run, so this list is locked. Pick All scenarios to choose your own.`,
    rerunFallback:
      "That run's versions are unlocked now, so this run doesn't use its split.",
  },
  heldBack: (n: number, tools: string[]) =>
    n
      ? `${n} scenario${n === 1 ? "" : "s"} held back: ${tools.join(", ")} ${tools.length === 1 ? "reaches" : "reach"} production`
      : `${tools.join(", ")} ${tools.length === 1 ? "reaches" : "reach"} production, so this test blocks ${tools.length === 1 ? "its" : "their"} calls`,
  details: "Details",
  hideDetails: "Hide details",
  blockedTool: (tool: string) =>
    `Blocked: ${tool} reaches production, so this test blocks its calls. Serve it from the agent's tools service or remove it.`,
  usedBy: (names: string[]) => `Scenarios that use it: ${names.join(", ")}.`,
  allBlocked: (tools: string[]) =>
    `Every selected scenario needs ${tools.join(", ")}, which this test blocks. Serve it from the agent's tools service or remove it, then run again.`,
  cancel: "Cancel",
  run: "Run",
  runAnyway: "Run anyway",
  // How many scenarios the run sends; held ones are never sent.
  runCount: (n: number) => `Run ${n} ${n === 1 ? "scenario" : "scenarios"}`,
  heldBackLabel: "Held back",
  heldBackNote: "never sent, recorded as not run",
  heldScenarios: (n: number) => `${n} ${n === 1 ? "scenario" : "scenarios"}`,
  howToFix: "How to fix",
  heldGrid: { scenarios: "Scenarios", saw: "What we saw", fix: "Fix" },
  heldUnlisted: (n: number) => `and ${n} more`,
  showAllNames: (n: number) => `Show all ${n}`,
  showFewer: "Show fewer",
  heldFallback: "Held back",
  // Held-back rows in our words: what the report words per scenario, or not at all.
  heldCodes: {
    pair_failed: "These versions failed their check together",
    not_validated: "Not validated on these versions",
    not_active: "Validated, not saved yet",
    proof_failed: "Its proof failed",
    tool_not_on_agent: "Needs a tool this agent version doesn't have",
    scenario_archived: "Archived",
    unreadable: "Its seed records couldn't be read",
  },
  showWhich: "Show which",
  hideWhich: "Hide",
  changedTitle: "Changed since proved",
  changedHint: "Validate them before relying on the results.",
  allHeld: "Every picked scenario is held back, so nothing would run.",
  starting: "Starting…",
};

type LockedVersion = { label?: string | null } | null | undefined;
type VersionLabel = string | null | undefined;

const SPLIT_NAMES: Record<string, string> = { train: "Train", test: "Test" };

// The lock a run ran under and the split it ran: "Lock 2026.11.1 · Test".
export const lockedVersionSplitLabel = (
  lockedVersion: LockedVersion,
  split?: string | null,
) =>
  [
    lockedVersion?.label && `Lock ${lockedVersion.label}`,
    split && SPLIT_NAMES[split],
  ]
    .filter(Boolean)
    .join(" · ");

// The same, inside a line of lowercase pieces: "lock 2026.11.1 · test".
export const lockedVersionSplitInline = (
  lockedVersion: LockedVersion,
  split?: string | null,
) =>
  [lockedVersion?.label && `lock ${lockedVersion.label}`, split]
    .filter(Boolean)
    .join(" · ");

// The run's agent is not the one its environment version was built with.
const shortVersion = (prefix: string, label: VersionLabel) => {
  const number = /^v(\d+)$/i.exec(label || "")?.[1];
  if (number) return `${prefix}${number}`;
  return label ? `${prefix} ${label}` : null;
};
export const agentDiffersTag = (
  agentLabel: VersionLabel,
  envLabel: VersionLabel,
) => {
  const agent = shortVersion("A", agentLabel);
  const env = shortVersion("E", envLabel);
  return agent && env
    ? `${agent} differs from ${env}`
    : "Agent differs from its environment version";
};
export const agentDiffersHint = (
  agentLabel: VersionLabel,
  envLabel: VersionLabel,
) =>
  agentLabel && envLabel
    ? `This run used agent ${agentLabel}. Environment ${envLabel} was built from a different agent version, so compare its results with older runs carefully.`
    : "This run used a different agent version than the one its environment version was built from, so compare its results with older runs carefully.";
