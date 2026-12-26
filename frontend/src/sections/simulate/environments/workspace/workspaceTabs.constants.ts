// The workspace views. Each has its own id, so a deep link (?tab=contract)
// opens it. The rail shows WORKSPACE_TAB_GROUPS below, and a group with more
// than one view lists them in a second row. Overview is the default landing
// view. Scenarios, Evaluations,
// Runs and Epochs badge the length of their matching env-state slice. The
// Overview id is "overview" (URL reads ?tab=overview), and its panel
// component/folder keep the OverviewPanel name.
export const WORKSPACE_TABS = [
  { id: "overview", label: "Overview", icon: "solar:widget-5-linear" },
  { id: "world", label: "World & tools", icon: "solar:global-linear" },
  { id: "contract", label: "Contract", icon: "solar:document-text-linear" },
  { id: "actors", label: "Actors", icon: "solar:users-group-rounded-linear" },
  { id: "composition", label: "Alignment", icon: "solar:routing-2-linear" },
  {
    id: "scenarios",
    label: "Scenarios",
    icon: "solar:layers-minimalistic-linear",
    badge: "scenarios",
  },
  {
    id: "evals",
    label: "Evaluations",
    icon: "solar:shield-check-linear",
    badge: "evals",
  },
  {
    id: "runs",
    label: "Runs",
    icon: "solar:play-circle-linear",
    badge: "runs",
  },
  // Shown only once the environment has a fix (Fix my agent).
  {
    id: "improvements",
    label: "Epochs",
    icon: "solar:magic-stick-3-linear",
    badge: "improvements",
  },
  // Shown only once RL training is in use here: rl-access says locked or has sessions.
  {
    id: "rl-training",
    label: "RL training",
    icon: "solar:cpu-bolt-linear",
    badge: "rlRuns",
  },
  // Shown only when the environment has versioning switched on.
  { id: "versions", label: "History", icon: "solar:history-linear" },
  {
    id: "settings",
    label: "Settings",
    icon: "solar:settings-linear",
  },
];

// The rail, kept short as features land. World holds what defines the
// environment; Runs holds everything that ran against it. History stays a tab of
// its own: it covers environment, agent and scenario versions, so it can't live
// under the environment's version pin. Settings is a gear at the end of the
// rail, not a group. A group shows while any of its views can, and opens on its
// first visible view.
export const WORKSPACE_TAB_GROUPS = [
  { id: "overview", label: "Overview", children: ["overview"] },
  {
    id: "setup",
    label: "World",
    children: ["world", "contract", "actors", "composition"],
  },
  {
    id: "scenarios",
    label: "Scenarios",
    children: ["scenarios"],
    badge: "scenarios",
  },
  { id: "evals", label: "Evaluations", children: ["evals"], badge: "evals" },
  {
    id: "runs",
    label: "Runs",
    children: ["runs", "improvements", "rl-training"],
    badge: "runs",
  },
  // Shown only when the environment has versioning switched on.
  { id: "versions", label: "History", children: ["versions"] },
];

// Inside a group a view can read differently than its own name, so the second
// row never repeats the group's: World → Tools & data, Runs → Simulations.
export const WORKSPACE_SUB_TAB_LABEL = {
  world: "Tools & data",
  runs: "Simulations",
  "rl-training": "Training runs",
};

export const GAP_AREA_TO_TAB = {
  Contract: "contract",
  Grading: "evals",
  Tools: "world",
};

export const TAB_UNAVAILABLE_COPY = {
  runs: "Runs opens once this environment has a run. Showing the Overview.",
  improvements:
    "Epochs opens once an Epoch has run here. Showing the Overview.",
  versions: "History is off for this environment. Showing the Overview.",
  "rl-training":
    "Training runs opens once RL training is set up here. Showing the Overview.",
  actors: "This environment has no actors to show. Showing the Overview.",
};

export const TAB_WAITING_COPY = {
  now: (phase: string, tab: string) =>
    `${phase}… ${tab} opens once it's written.`,
  next: (tab: string, phase: string) =>
    `${tab} opens after ${phase.toLowerCase()}.`,
};

export const TAB_SKELETON_COPY = {
  world: {
    graph: "Capability graph",
    graphSub: "Tools, flows, personas and guardrails as one picture",
    tools: "Tools",
  },
  contract: {
    rules: "Rules",
    addRule: "Add rule",
    useCases: "Use cases",
    addUseCase: "Add use case",
  },
  actors: {
    add: "Add actor",
    title: "Actors",
    everyRun: "In every run",
    callerSide: "On the caller's side",
    inWorld: "In the world",
    connect: "How they connect",
    connectSub: "Who can reach whom in a run",
  },
  scenarios: {
    search: "Search scenarios by name, task or use case…",
    filter: "Filter",
    display: "Display",
    add: "Add",
    columns: {
      pick: "",
      no: "#",
      scenario: "Scenario",
      persona: "Persona",
      situation: "Situation",
    },
  },
  evals: {
    suggested: "Suggested for this environment",
    addAll: "Add all",
    add: "Add",
    added: "Added evaluations",
  },
};
