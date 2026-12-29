export interface FixedTraceColumn {
  key: string;
  label: string;
  defaultOn: boolean;
  width?: number;
  group: string;
}

export const CALL_DETAILS_COL_WIDTH = 360;

/*
  Column picker vocabulary. `defaultOn` is what shows on first load: the run's
  own outcome (Run details), the differentiating persona and the system metrics
  read a run at a glance; the restated Scenario column starts hidden. The run's
  evaluations aren't listed here: they come from the calls API, and the picker
  offers each one on its own.
*/
export const TRACE_COLUMNS: FixedTraceColumn[] = [
  {
    key: "callDetails",
    label: "Run details",
    defaultOn: true,
    width: CALL_DETAILS_COL_WIDTH,
    group: "Run details",
  },
  {
    key: "persona",
    label: "Persona",
    defaultOn: true,
    width: 200,
    group: "Scenario details",
  },
  {
    key: "scenario",
    label: "Scenario",
    defaultOn: true,
    width: 420,
    group: "Scenario details",
  },
  {
    key: "situation",
    label: "Situation",
    defaultOn: false,
    width: 420,
    group: "Scenario details",
  },
  {
    key: "subGoals",
    label: "Sub-goals",
    defaultOn: false,
    width: 320,
    group: "Scenario details",
  },
  {
    key: "idealOutcome",
    label: "Ideal outcome",
    defaultOn: false,
    width: 420,
    group: "Scenario details",
  },
  {
    key: "conversationBranch",
    label: "Conversation branch",
    defaultOn: false,
    width: 320,
    group: "Scenario details",
  },
  {
    key: "backgroundNoise",
    label: "Background noise",
    defaultOn: true,
    width: 170,
    group: "Scenario details",
  },
  {
    key: "csat",
    label: "CSAT",
    defaultOn: true,
    width: 84,
    group: "System metrics",
  },
  {
    key: "turns",
    label: "Turns",
    defaultOn: true,
    width: 92,
    group: "System metrics",
  },
  {
    key: "latency",
    label: "Latency",
    defaultOn: true,
    width: 96,
    group: "System metrics",
  },
  {
    key: "stopLatency",
    label: "Stop latency",
    defaultOn: true,
    width: 140,
    group: "System metrics",
  },
  {
    key: "aiInterruptions",
    label: "AI interruptions",
    defaultOn: true,
    width: 150,
    group: "System metrics",
  },
  {
    key: "tokens",
    label: "Tokens",
    defaultOn: true,
    width: 96,
    group: "System metrics",
  },
  {
    key: "subGoalEvals",
    label: "Sub-goal Results",
    defaultOn: false,
    group: "Sub-goal Results",
  },
];
