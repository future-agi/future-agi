/*
  Running an agent's environment on your own machine with ALK, the
  open-source Agent Learning Kit (plan alk.md, T12, T37). The commands are
  ALK's own quickstart: install, the offline doctor, then the harness, which
  reads the agent's code, builds its world and scenarios and runs them.

  What it contacts is said, not implied (alk.md "Documentation must say when
  a function contacts a provider or platform service"): the model provider
  the harness uses, and Future AGI only when it is connected. Cloud features
  are not promised locally.
*/

/** The copy-paste block: install, check, build and run for one agent folder. */
export const alkCommandsOf = ({ path = "./my-agent", count = 10 } = {}) =>
  [
    "pip install agent-learning-kit",
    "agent-learn doctor",
    `agent-learn harness auto --path ${path} --count ${count}`,
  ].join("\n");

/**
 * What leaves your machine, row by row (alk.md: say when a function contacts a
 * provider or platform service). No absolute claims — each row says when.
 */
export const ALK_BOUNDARIES = [
  {
    id: "model",
    what: "Your model provider",
    state: "Model steps",
    detail: "Your key stays local",
  },
  {
    id: "telemetry",
    what: "Future AGI telemetry",
    state: "Off",
    detail: "agent-learn connect",
  },
  {
    id: "update",
    what: "Update check",
    state: "On",
    detail: "AGENT_LEARN_NO_UPDATE_CHECK=1",
  },
  {
    id: "connected",
    what: "Future AGI, once connected",
    state: "Opt-in",
    detail: "Results and traces you choose",
  },
  { id: "else", what: "Anything else", state: "None", detail: "" },
];

/** What a local run needs, and where its isolation stops. */
export const ALK_NEEDS = [
  { id: "python", label: "Python", detail: "3.10+" },
  { id: "docker", label: "Docker", detail: "Container worlds only" },
  { id: "isolation", label: "Isolation", detail: "World container only" },
];

/** What stays in the cloud product. */
export const ALK_CLOUD_ONLY = ["Epochs", "Insights", "Shared run history"];

export const ALK_DOC_LINKS = [
  {
    label: "Network boundaries",
    href: "https://docs.futureagi.com/alk/network-boundaries",
  },
  {
    label: "Supported worlds and bundle formats",
    href: "https://docs.futureagi.com/alk/supported-worlds",
  },
];
