interface SourceRole {
  id: string;
  label: string;
  option: string;
  note: string;
}

interface SourceVisibility {
  id: string;
  label: string;
  note: string;
}

export const ROLES: SourceRole[] = [
  {
    id: "policy",
    label: "Rules",
    option: "Rules to grade against",
    note: "Sentences like “refunds over $200 need approval” become rules checked on every run.",
  },
  {
    id: "reference",
    label: "Reference",
    option: "Reference for the agent",
    note: "The agent can look things up in it. Nothing is graded from it.",
  },
  {
    id: "seed_records",
    label: "Records",
    option: "Records for the world",
    note: "Its rows fill the world's tables, which is what the agent's tools return.",
  },
  {
    id: "evaluation_reference",
    label: "Grader answers",
    option: "Answers for the grader",
    note: "Expected answers. Hidden from the agent and the simulated customer.",
  },
];

export const VISIBILITY: SourceVisibility[] = [
  {
    id: "agent",
    label: "The agent, directly",
    note: "The agent reads the file itself, like a reference it can look up.",
  },
  {
    id: "tool",
    label: "Through tools only",
    note: "The agent never sees the file, only what the world's tools return from it.",
  },
  {
    id: "evaluator",
    label: "Grader only",
    note: "Used to grade. It never reaches the agent or the customer.",
  },
];

// In the world once accepted; anything else is still waiting or can't be used.
export const isSaved = (source: { status?: string | null }): boolean =>
  source.status === "ready" || source.status === "rows_rejected";
