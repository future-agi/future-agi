/* Troubleshooting for the RL training tab: problem, then what to do. */
export const TROUBLE_ROWS = [
  {
    problem: "Session refused (no capacity)",
    fix: "Your trainer retries after 30 s. Open fewer sessions at once.",
  },
  {
    problem: "Out of credits",
    fix: "Training stops. Raise the credit limit, then run the command again.",
  },
  {
    problem: "Key revoked or wrong",
    fix: "Check key. If it is revoked, create a new one and update your trainer.",
  },
  {
    problem: "First attempt is Not scored",
    fix: "Open it. It was a grading error or cancelled, and the attempt says why.",
  },
  {
    problem: "Test tasks refused",
    fix: "By design. Test runs on the platform, never through the endpoint.",
  },
  {
    problem: "Agent way skips tasks with simulated actors",
    fix: "Your own agent cannot answer actors. Use the model way, or move those tasks.",
  },
  {
    problem: "Model way is unavailable",
    fix: "It needs an agent hosted from source. Host the agent here, or use the agent way.",
  },
  {
    problem: "Lock is stale",
    fix: "The environment changed since the lock. Lock the new version.",
  },
];
