/**
 * The computer that an agent works in stands in the list like any sandbox: the
 * server makes it in the same way and only gives it a reserved name, which no
 * sandbox of a person can have. It may be hibernated or deleted like others,
 * but the command that runs in it is cut off then.
 */
export const isAgentComputer = (sandbox) =>
  sandbox?.origin !== "agent_run" &&
  typeof sandbox?.name === "string" &&
  sandbox.name.startsWith("agent-computer-");

export const AGENT_COMPUTER_TAG = "Agent's computer";

export const AGENT_AT_WORK =
  "An agent works in this computer, yours or a colleague's. A command that it runs now is cut off.";
