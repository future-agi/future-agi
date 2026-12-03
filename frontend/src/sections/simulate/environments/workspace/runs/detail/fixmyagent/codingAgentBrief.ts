import { OUTSIDE_ATTEMPTS_MAX } from "src/api/simulate-environments/codingAgent";
import type { AgentFixCodingAgentBriefApi } from "src/generated/api-contracts/api.schemas";

export const FIX_WITH_CODING_AGENT = "Fix with your coding agent";
export const FIX_WITH_CODING_AGENT_HINT =
  "Your coding agent (Claude Code, Cursor, Codex) gets a brief, writes the fix in your repo, and sends each attempt back. Future AGI checks every attempt and gives a verdict.";

export const codingAgentBriefKey = (sourceRunId: string) =>
  ["coding-agent-brief", sourceRunId] as const;

// Who pays for checking the attempts, and how many the run has left.
export function attemptsLine(
  attempts: AgentFixCodingAgentBriefApi["attempts"] | undefined,
): string {
  const max = attempts?.max ?? OUTSIDE_ATTEMPTS_MAX;
  const cost =
    "Future AGI checks each attempt your coding agent sends as an Epoch on this run, and charges it to this workspace's credits.";
  if (!attempts) return `${cost} A run takes at most ${max} attempts.`;
  const left = Math.max(max - attempts.used, 0);
  return `${cost} A run takes at most ${max} attempts; this one has ${left} left.`;
}
