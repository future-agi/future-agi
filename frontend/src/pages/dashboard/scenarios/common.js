// The last word of each step is joined to the one before it (a no-break
// space), so a step never ends on a word alone.
export const LIST_ITEMS = [
  {
    title: "Define scenario details",
    description:
      "Name the scenario, pick the agent to test and say how many scenarios to\u00a0generate.",
  },
  {
    title: "Build the conversation",
    description:
      "Draw the flow in the workflow builder, import a dataset, or upload scripts for your agent to\u00a0follow.",
  },
  {
    title: "Add personas and inputs",
    description:
      "Choose who is calling and add the details that make each scenario\u00a0different.",
  },
];

export const SCENARIO_TYPES = {
  graph: {
    id: "workflow_builder",
    icon: "/assets/icons/navbar/ic_sessions.svg",
  },
  dataset: {
    id: "import_dataset",
    icon: "/assets/icons/navbar/hugeicons.svg",
  },
  script: {
    id: "upload_script",
    icon: "/assets/icons/components/ic_script.svg",
  },
};

export const SCENARIO_STATUS = {
  PROCESSING: "Processing",
  COMPLETED: "Completed",
  FAILED: "Failed",
};
