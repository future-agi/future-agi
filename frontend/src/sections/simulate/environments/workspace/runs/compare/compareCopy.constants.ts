import { VERSIONS_COPY } from "../../versions/versions.constants";

// A run by its number, or a check run by its name.
type RunName = number | string;

// "Run 2", "Runs 2 and 3", "Runs 2, 3 and 5", or named check runs.
const runsNamed = (items: RunName[]) => {
  if (items.every((one) => typeof one === "number")) {
    return items.length > 1
      ? `Runs ${items.slice(0, -1).join(", ")} and ${items.at(-1)}`
      : `Run ${items[0]}`;
  }
  const names = items.map((one) =>
    typeof one === "number" ? `Run ${one}` : one,
  );
  return names.length > 1
    ? `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`
    : names[0];
};
const lowerFirst = (text: string) =>
  text ? `${text[0].toLowerCase()}${text.slice(1)}` : "";
const runRef = (target: RunName) =>
  typeof target === "number" ? `Run ${target}` : target;

type VersionChange = {
  piece: "environment" | "suite";
  from: { label?: string | null };
  to: { label?: string | null };
};
const numbered = (version: { label?: string | null }) =>
  version.label || VERSIONS_COPY.unlabelled;
const PIECE_WORD = { environment: "environment", suite: "scenarios" };
// "environment v4 → v3", from the baseline's version to the run's.
const versionStep = ({ piece, from, to }: VersionChange) =>
  `${PIECE_WORD[piece]} ${numbered(from)} → ${numbered(to)}`;

// Comparing 2 to 8 finished runs of the same environment, picked on the Runs
// tab, scenario by scenario. The first run picked is the baseline.
export const COMPARE_COPY = {
  heading: "Compare runs",
  pick: "Select 2 to 8 finished runs to compare",
  picked: (count: number) =>
    count < 8
      ? `${count} of 8 selected`
      : "8 of 8 selected. Clear one to pick another",
  selectRun: (label: string) => `Select ${label}`,
  onlyFinished: "Only finished runs can be compared",
  atCap: "8 runs already selected",
  compare: "Compare",
  clear: "Clear",
  back: "Back to runs",
  baseline: "baseline",
  runLabel: (agent?: string | null, environment?: string | null) =>
    [agent && `agent ${agent}`, environment && `environment ${environment}`]
      .filter(Boolean)
      .join(" × ") || "before versioning",
  run: (ordinal: number) => `Run ${ordinal}`,
  checkRun: (label: string) => `Check run ${label}`,
  removeRun: (name: RunName) =>
    `Remove ${typeof name === "number" ? `run ${name}` : lowerFirst(name)}`,
  removeFromComparison: "Remove from this comparison",
  makeBaseline: "Make baseline",
  makeRunBaseline: (name: RunName) =>
    `Make ${typeof name === "number" ? `run ${name}` : lowerFirst(name)} the baseline`,
  addRun: "Add run",
  noMoreRuns: "No other finished runs",
  loading: "Comparing runs…",
  error: "Couldn't compare these runs",
  errorBody: "Go back to the runs and pick other finished runs.",
  // The comparison on screen is from before a run was taken up again.
  waitingForRun: (ordinal?: number | null) =>
    `${ordinal ? `Run ${ordinal}` : "One of these runs"} is being graded again. These are its earlier results; they update when it finishes.`,
  refused: (ordinal?: number | null) =>
    ordinal ? `Run ${ordinal} can't be compared` : "A run can't be compared",
  removeRefused: (ordinal?: number | null) =>
    ordinal ? `Remove run ${ordinal}` : "Remove that run",
  tooFew: "Pick at least 2 finished runs to compare",
  empty: "No scenarios match",
  chartTitle: "Score distribution",
  chartEval: "Evaluation",
  noScores: "No evaluation scores in these runs",
  tableTitle: "Scenario by scenario",
  showDiff: "Show diff",
  showDiffHint:
    "Arrows show each call's change against the baseline run's call for the same trial.",
  notRun: "Not run",
  // A run that ran the scenario, but fewer trials than the line shows.
  ranTrials: (n: number) => `Ran ${n} ${n === 1 ? "trial" : "trials"}`,
  trialCount: (n: number) => `${n} ${n === 1 ? "trial" : "trials"}`,
  trialsEach: (n: number) => `${n} ${n === 1 ? "trial" : "trials"} each`,
  envVersion: (label: string) => `env ${label}`,
  scenarios: (n: number) => `${n} ${n === 1 ? "scenario" : "scenarios"}`,
  notInEveryRun: (n: number) => `${n} not in every run`,
  changedVs: (n: number, target: RunName) =>
    `${n} changed vs ${runRef(target)}`,
  numbersFor: "Numbers for",
  baselineTag: "Baseline",
  mustPassRegressed: (n: number) =>
    `${n} must-pass ${n === 1 ? "test" : "tests"}`,
  // Only "not failed on the baseline" is known: it may not have run there.
  mustPassRegressedTail: (n: number) =>
    ` ${n === 1 ? "fails" : "fail"} now and didn't fail on the baseline`,
  mustPassFailsIn: (runs: RunName[]) =>
    `fails in ${runs.map(runRef).join(", ")}`,
  show: "Show",
  hide: "Hide",
  comparingRuns: (n: number) => `Comparing ${n} runs`,
  callId: "Call ID",
  updating: "Updating the comparison",
  simulatorTag: "Simulator",
  simulatorTitle: "Simulated caller · not scored",
  simulatorFix:
    "A caller that won't follow the scenario isn't a test. Fix the scenario's simulator policy, not the agent.",
  environmentTag: "Environment",
  environmentTitle: "Environment broke · not scored",
  environmentFix:
    "The call broke on the environment's side, so it says nothing about the agent. Fix the environment, then run it again.",
  artifactTag: "Evidence",
  artifactTitle: "Evidence missing · not scored",
  artifactFix:
    "Required trial evidence wasn't captured, so it says nothing about the agent. Run it again, or check tool capture if this keeps happening.",
  copyCallId: "Copy call ID",
  full: "Full width",
  exitFull: "Exit full width",
  voice: "Voice",
  chat: "Chat",
  vsRun: (target: RunName) => `vs ${runRef(target)}`,
  was: (label: string) => `was ${label}`,
  subGoals: (met: number, total: number) => `${met}/${total} sub-goals`,
  // `better` is null for a run that isn't comparable with the baseline.
  diffSpoken: ({
    up,
    better,
    text,
  }: {
    up: boolean;
    better?: boolean | null;
    text: string;
  }) =>
    better == null
      ? `${up ? "up" : "down"} ${text}`
      : `${up ? "up" : "down"} ${text}, ${better ? "better" : "worse"}`,
  scenarioColumn: "Scenario",
  openCall: "Open call",
  trial: (n: number) => `Trial ${n}`,
  edited: "Edited",
  editedHint: "Scenario content differs from the baseline",
  playedEdited: (ordinals: RunName[]) =>
    `${runsNamed(ordinals)} played the edited version`,
  cantVerify: "Can't verify",
  notPinned: (ordinals: RunName[]) =>
    `Can't check ${runsNamed(ordinals)} against the baseline's scenario version`,
  cantVerifyHint:
    "Only one side was pinned to a scenario version, so we can't tell whether it played the same scenario as the baseline.",
  openRow: (name: string) => `Open calls for ${name}`,
  // A run of a split compares with the baseline only on the same split of the same versions.
  notComparable: (ordinals: RunName[]) =>
    `${runsNamed(ordinals)} ran other versions or another split than the baseline, so ${
      ordinals.length > 1 ? "their" : "its"
    } results don't show better or worse.`,
  // Runs pinned to another environment or scenario version than the baseline.
  versions: {
    environmentChanged:
      "The environment changed between these runs, so a score can move without the agent changing.",
    scenariosChanged:
      "The scenarios changed between these runs, so a score can move without the agent changing.",
    line: (name: string, changes: VersionChange[]) =>
      `${name}: ${changes.map(versionStep).join(" and ")}.`,
    view: "View changes",
    viewFor: (name: string) => `View changes for ${name}`,
    drawerTitle: "What changed",
    drawerHint: (name: string, baseline: string) =>
      `${name} compared with ${baseline}, the baseline`,
    baseline: "Baseline",
    compared: "Compared run",
    pieces: { environment: "Environment", suite: "Scenarios" },
    version: numbered,
    scenario: "Scenario",
    restored: "Restored",
    fieldsChanged: (words: string[]) => `${words.join(", ")} changed`,
  },
  showTrials: "Show trials",
  hideTrials: "Hide trials",
  prevScenario: "Previous scenario (↑)",
  nextScenario: "Next scenario (↓)",
};
