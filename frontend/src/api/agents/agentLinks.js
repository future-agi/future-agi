// What names a project's agent: the agents, and each project's own record and
// environments, which its pages keep for a while.
const AGENT_LINK_KEYS = [
  ["agents", "connected"],
  ["project-detail"],
  ["harness-environments-for-project"],
];

/**
 * Reads all of it again once an agent was connected or linked. Every project's,
 * not only the one picked: an agent that moves leaves the project it had.
 */
export const refreshAgentLinks = (queryClient) =>
  Promise.all(
    AGENT_LINK_KEYS.map((queryKey) =>
      queryClient.invalidateQueries({ queryKey }),
    ),
  );
