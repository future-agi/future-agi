/* Agents connected while the demo is open, before they have an environment. */
import { newId, nowIso, uid } from "../../ids";
import { ENVIRONMENTS } from "./environments";

const CONNECTED = [];

export const connectAgent = (spec) => {
  const agent = {
    id: newId("agent"),
    versionId: newId("version"),
    at: nowIso(),
    ...spec,
  };
  CONNECTED.unshift(agent);
  return agent;
};

/** Connected, with no environment yet. */
export const waitingAgents = () =>
  CONNECTED.filter(
    (agent) => !ENVIRONMENTS.some((env) => env.agent.id === agent.id),
  );

/** An agent by id, as something a build can start from. */
export const connectedAgent = (id) => {
  const known = CONNECTED.find((agent) => agent.id === id);
  if (known) return known;
  const env = ENVIRONMENTS.find((one) => one.agent.id === id);
  return (
    env && {
      ...env.agent,
      repository: env.repository,
      sourceKind: env.sourceKind,
      version: { ref: "main", commit: env.agentVersions.at(-1).commit },
    }
  );
};

/* The code the GitHub App can read, and what a scan finds in each. */
export const REPOSITORIES = [
  {
    id: 4101,
    full_name: "maple-lane/returns-desk",
    default_branch: "main",
    private: true,
    agents: [
      { name: "returns-desk", entry: "agent/main.py", subfolder: "" },
      {
        name: "warranty-desk",
        entry: "warranty/main.py",
        subfolder: "warranty",
      },
    ],
  },
  {
    id: 4102,
    full_name: "maple-lane/store-support-agent",
    default_branch: "main",
    private: true,
    agents: [{ name: "store-support", entry: "agent/main.py", subfolder: "" }],
  },
  {
    id: 4103,
    full_name: "maple-lane/style-guide",
    default_branch: "main",
    private: false,
    agents: [],
  },
];
export const GITHUB_CONNECTION = uid("connection:github");
