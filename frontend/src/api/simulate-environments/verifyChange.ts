import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";

import type {
  AgentFixRunApi,
  AgentFixRunDetailApi,
  AgentFixVerifyCreateApi,
  AgentFixVerifyOptionsApi,
} from "src/generated/api-contracts/api.schemas";
import axios, { endpoints } from "src/utils/axios";

import { isOutsideAttempt } from "./codingAgent";
import { refreshFixRuns } from "./fixRuns";

type FixLike = Partial<
  Pick<
    AgentFixRunApi,
    | "mode"
    | "request"
    | "checked_version"
    | "baseline_run"
    | "source_run_number"
  >
>;

// A Path 2B sandbox-free change verification (Verify a change) on a user-picked
// agent version, distinct from a coding-agent outside attempt or a full Epoch.
export const isVerifyChange = (fix: FixLike | null | undefined): boolean =>
  Boolean(fix?.request?.verify_change?.candidate_agent_version_id);

// Either a Verify a change run or a coding-agent outside attempt.
export const isVerifyMode = (fix: FixLike | null | undefined): boolean =>
  fix?.mode === "verify" || isVerifyChange(fix) || isOutsideAttempt(fix);

// Human-readable title for a Verify a change run, e.g. "Verify v4 against Run 2".
export function verifyTitle(fix: FixLike | null | undefined): string {
  const checked =
    fix?.checked_version?.label ||
    (fix?.checked_version?.version_number != null
      ? `v${fix.checked_version.version_number}`
      : null) ||
    (fix?.request?.verify_change?.candidate_version_number != null
      ? `v${fix.request.verify_change.candidate_version_number}`
      : null);
  const baselineNum = fix?.baseline_run?.number ?? fix?.source_run_number;
  if (checked && baselineNum != null) {
    return `Verify ${checked} against Run ${baselineNum}`;
  }
  if (checked) return `Verify ${checked}`;
  if (baselineNum != null) return `Verify against Run ${baselineNum}`;
  return "Verify a change";
}

export const verifyOptionsKey = (
  envId: string | null | undefined,
  sourceRunId?: string | null,
) =>
  sourceRunId
    ? (["agent-fix-verify-options", envId ?? null, sourceRunId] as const)
    : (["agent-fix-verify-options", envId ?? null] as const);

export async function getVerifyOptions(
  envId: string,
  sourceRunId?: string | null,
  { signal }: { signal?: AbortSignal } = {},
): Promise<AgentFixVerifyOptionsApi> {
  const res = await axios.get<AgentFixVerifyOptionsApi>(
    endpoints.agentFixRuns.verifyOptions(),
    {
      signal,
      params: {
        environment_id: envId,
        ...(sourceRunId ? { source_run_id: sourceRunId } : {}),
      },
    },
  );
  return res.data;
}

export function useVerifyOptions(
  envId: string | null | undefined,
  sourceRunId?: string | null,
  { enabled = true }: { enabled?: boolean } = {},
) {
  return useQuery({
    queryKey: verifyOptionsKey(envId, sourceRunId),
    queryFn: ({ signal }) =>
      getVerifyOptions(envId as string, sourceRunId, { signal }),
    enabled: enabled && Boolean(envId),
    placeholderData: keepPreviousData,
    meta: { errorHandled: true },
  });
}

export async function startVerifyChange(
  body: AgentFixVerifyCreateApi,
): Promise<AgentFixRunDetailApi> {
  const res = await axios.post<AgentFixRunDetailApi>(
    endpoints.agentFixRuns.verifyChange(),
    body,
  );
  return res.data;
}

export function useStartVerifyChange(envId: string | null | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    meta: { errorHandled: true },
    mutationFn: (body: AgentFixVerifyCreateApi) => startVerifyChange(body),
    onSuccess: (fix) => {
      const targetEnvId = fix?.environment_id || envId;
      if (targetEnvId) {
        refreshFixRuns(queryClient, targetEnvId);
        queryClient.invalidateQueries({
          queryKey: ["agent-fix-verify-options", targetEnvId],
        });
      }
    },
  });
}
