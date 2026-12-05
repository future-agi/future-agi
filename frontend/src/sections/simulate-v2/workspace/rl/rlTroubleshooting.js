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
    problem: "Session ended on its own",
    fix: "It sat idle 15 min or ran 4 h. Start a new session; that attempt is Not scored.",
  },
  {
    problem: "Request refused as too large",
    fix: "Requests are capped at 2 MB. Send smaller tool results.",
  },
  {
    problem: "Attempts ended when a key was revoked or the release unlocked",
    fix: "Running attempts end Not scored and cost nothing. Create a key or lock again.",
  },
  {
    problem: "One task causes most Not scored",
    fix: "Its grader or scenario is the problem, not your model. Open its attempts, then fix or move the task.",
  },
  {
    problem: "Lock is stale",
    fix: "The environment changed since the lock. Lock the new version.",
  },
];
