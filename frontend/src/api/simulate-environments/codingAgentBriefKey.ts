import type { QueryClient } from "@tanstack/react-query";

export const CODING_AGENT_BRIEF_KEY_PREFIX = ["coding-agent-brief"] as const;
export const CODING_AGENT_BRIEF_STALE_MS = 30_000;
export const CODING_AGENT_BRIEF_GC_MS = 5 * 60_000;

export const codingAgentBriefKey = (sourceRunId: string) =>
  [...CODING_AGENT_BRIEF_KEY_PREFIX, sourceRunId] as const;

export function invalidateCodingAgentBrief(
  queryClient: Pick<QueryClient, "invalidateQueries">,
  options?: {
    sourceRunId?: string;
    refetchType?: "active" | "inactive" | "all" | "none";
  },
) {
  return queryClient.invalidateQueries({
    queryKey: options?.sourceRunId
      ? codingAgentBriefKey(options.sourceRunId)
      : CODING_AGENT_BRIEF_KEY_PREFIX,
    ...(options?.refetchType ? { refetchType: options.refetchType } : {}),
  });
}
