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

/**
 * The chat that an agent's computer works for, as { runId, title }. The server
 * names it only to people who can open it, and an older one names none.
 */
export const chatOfComputer = (sandbox) =>
  (isAgentComputer(sandbox) && sandbox.usedBy?.[0]) || null;

/** What a person is told before they stop an agent's computer. */
export const agentAtWork = (sandbox) => {
  const title = chatOfComputer(sandbox)?.title;
  const who = title ? `for the chat "${title}"` : "yours or a colleague's";
  return `An agent works in this computer, ${who}. A command that it runs now is cut off.`;
};
