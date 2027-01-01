import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  type EpochSocketEvent,
  useEpochSocket,
} from "src/hooks/useEpochSocket";

import type {
  AgentFixAttemptVerdictApi,
  AgentFixCodingAgentBriefApi,
  AgentFixFailureApi,
  AgentFixRunApi,
  CapabilitiesResponseApi,
} from "src/generated/api-contracts/api.schemas";
import {
  CAPABILITY,
  useCapabilities,
  useFeatureAllowed,
} from "src/hooks/useCapabilities";
import axios, { endpoints } from "src/utils/axios";

import {
  FIX_LIVE_STATES,
  FIX_POLL_DISCONNECTED_MS,
  FIX_POLL_FALLBACK_MS,
  OUR_FAILURES,
} from "./fixRuns";

// An Epoch as the attempt reads take it: its list read and its detail read both fit.
type AttemptFix = Pick<AgentFixRunApi, "id" | "state" | "request">;

// A person's own coding agent (Claude Code, Cursor, Codex) fixes a finished run from
// a brief, submits its change with the `fagi` CLI, and Future AGI checks it as a short
// Epoch: an attempt. The backend setting turns all of it on; the capabilities read
// carries it, so nothing here probes a route that answers 404 while it is off.
export function useCodingAgentAttemptsEnabled(): boolean {
  const { data, isLoading, isError } = useCapabilities();
  const capabilities: CapabilitiesResponseApi | undefined = data;
  const { allowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  return (
    allowed &&
    !isLoading &&
    !isError &&
    capabilities?.coding_agent_attempts_enabled === true
  );
}

// An Epoch a coding agent's submitted change started. The first attempt has no
// attempt_of_id, so the request's outside candidate is the mark.
export const isOutsideAttempt = (
  fix: Partial<Pick<AgentFixRunApi, "request">> | null | undefined,
): boolean => fix?.request?.outside_candidate?.number != null;

// Transient locks while another Epoch is running or starting in the environment:
// the user can still copy the brief and fix locally, and submit once it ends.
const ACTIVE_EPOCH_BLOCKER_CODES = new Set([
  "fix_run_active",
  "issue_epoch_measuring",
]);

type BriefBlocker =
  | Pick<AgentFixFailureApi, "code" | "message">
  | null
  | undefined;

type BriefCopyCandidate = Pick<
  AgentFixCodingAgentBriefApi,
  "blocked" | "instructions" | "targets" | "attempts"
>;

export const isActiveEpochBlocker = (blocked: BriefBlocker): boolean =>
  Boolean(blocked?.code && ACTIVE_EPOCH_BLOCKER_CODES.has(blocked.code));

export const isBriefCopyable = (
  brief: BriefCopyCandidate | null | undefined,
): boolean => {
  if (!brief?.instructions?.trim()) return false;
  if (!brief.targets?.length) return false;
  if (!brief.attempts || brief.attempts.used >= brief.attempts.max) {
    return false;
  }
  return !brief.blocked || isActiveEpochBlocker(brief.blocked);
};

export async function getCodingAgentBrief(
  sourceRunId: string,
): Promise<AgentFixCodingAgentBriefApi> {
  const res = await axios.get(endpoints.agentFixRuns.codingAgentBrief(), {
    params: { source_run_id: sourceRunId },
  });
  return res.data;
}

// The setup a coding agent needs before it can follow the brief: the Future AGI
// MCP server (recommended, with submit_epoch_attempt) or the CLI and its login.
export function codingAgentSetup(setupUrl: string): string {
  return [
    "## Set up Future AGI first",
    "",
    "Use the Future AGI MCP server (recommended) or the `fagi` CLI. Skip this if your coding agent is already connected.",
    "",
    `1. **MCP server (Claude Code plugin / Cursor / Codex):** connect the Future AGI MCP server using the steps at ${setupUrl}, then call the \`submit_epoch_attempt\` MCP tool to submit each fix version (each version becomes a candidate, up to ${OUTSIDE_ATTEMPTS_MAX}).`,
    "2. **Or use the CLI:** install `npm install -g @future-agi/cli` (or use `npx -p @future-agi/cli fagi` in place of `fagi`), sign in with `fagi auth login`, and submit with `fagi epoch submit`.",
  ].join("\n");
}

// What "Copy for coding agent" copies: the setup, then the brief's own instructions
// exactly as the platform wrote them.
export const codingAgentPrompt = (
  brief: Pick<AgentFixCodingAgentBriefApi, "instructions">,
  setupUrl: string,
): string => `${codingAgentSetup(setupUrl)}\n\n---\n\n${brief.instructions}`;

export const attemptVerdictKey = (fixId: string | undefined) =>
  ["agent-fix-attempt-verdict", fixId] as const;

export async function getAttemptVerdict(
  fixId: string,
  { signal }: { signal?: AbortSignal } = {},
): Promise<AgentFixAttemptVerdictApi> {
  const res = await axios.get(endpoints.agentFixRuns.verdict(fixId), {
    signal,
  });
  return res.data;
}

interface AttemptVerdictRead {
  verdict: AgentFixAttemptVerdictApi | undefined;
  isLoading: boolean;
  error: Error | null;
  // Read the verdict again, after a read that failed.
  refetch: () => Promise<unknown>;
}

// An outside attempt's verdict, as its coding agent reads it: each check's status,
// and detail only on the checks that ran on cases the agent was given.
export function useAttemptVerdict(
  fix: AttemptFix | null | undefined,
  { enabled }: { enabled: boolean },
): AttemptVerdictRead {
  const queryClient = useQueryClient();
  const fixId = fix?.id;
  const isEnabled = enabled && isOutsideAttempt(fix);
  const [socketWanted, setSocketWanted] = useState(false);

  const { connected } = useEpochSocket({
    enabled: Boolean(fixId && isEnabled && socketWanted),
    onEvent: (msg: EpochSocketEvent) => {
      if (!fixId) return;
      if (
        msg.type === "reconnected" ||
        (msg.type === "epoch_update" &&
          String(msg.data.fix_run_id) === String(fixId))
      ) {
        queryClient.invalidateQueries({ queryKey: attemptVerdictKey(fixId) });
      }
    },
  });

  const { data, isLoading, error, refetch } = useQuery({
    queryKey: attemptVerdictKey(fixId),
    // Only enabled with an id (an outside attempt is a stored Epoch).
    queryFn: ({ signal }) => getAttemptVerdict(fixId as string, { signal }),
    enabled: isEnabled,
    refetchOnWindowFocus: false,
    refetchIntervalInBackground: false,
    refetchInterval: (query) =>
      FIX_LIVE_STATES.has(query.state.data?.state ?? fix?.state ?? "")
        ? connected
          ? FIX_POLL_FALLBACK_MS
          : FIX_POLL_DISCONNECTED_MS
        : false,
    meta: { errorHandled: true },
  });
  const liveVerdict =
    isEnabled && FIX_LIVE_STATES.has(data?.state ?? fix?.state ?? "");
  useEffect(() => {
    setSocketWanted(liveVerdict);
  }, [liveVerdict]);
  return { verdict: data, isLoading, error, refetch };
}

// The most outside attempts a run takes: the API's cap on an attempt's number
// (OUTSIDE_ATTEMPTS_MAX); codingAgent.contract.test.ts holds the two equal.
export const OUTSIDE_ATTEMPTS_MAX = 4;

// The run's last attempt: one that counts, numbered at the cap. Its coding agent can
// submit nothing more on the run; the next step is a new run.
export const usedTheRunsLastAttempt = (
  number: number | undefined,
  counted: boolean | null | undefined,
): boolean =>
  counted === true && number != null && number >= OUTSIDE_ATTEMPTS_MAX;

// The most credits an attempt's budget takes: the API's cap on budget_credits
// (BUDGET_CREDITS_MAX); codingAgent.contract.test.ts holds the two equal.
export const BUDGET_CREDITS_MAX = 500;

// What to do once an attempt is at that cap: a larger budget is refused.
export const RUN_FEWER_SCENARIOS =
  "Run the environment on fewer scenarios, then fix the new run.";

export const RUN_AGAIN = `This run has had its ${OUTSIDE_ATTEMPTS_MAX} attempts. Run the environment again, then fix the new run.`;

interface EndedAttempt {
  state: string;
  // The failure's code, on a failed attempt.
  code: string | null | undefined;
  number: number | undefined;
  counted: boolean | null | undefined;
  budgetCredits: number | undefined;
}

// A failure that is ours, not the change's: the coding agent can only send it again.
export const failedOnOurSide = (code: string | null | undefined): boolean =>
  !code || code === "fix_queue_timeout" || OUR_FAILURES.has(code);

// The next step after an attempt that ended out of budget, past its time limit or on
// our side: the same in its ending and under its checks. At the budget cap a larger
// budget is refused, so the run has to shrink. A counted attempt's tree was checked,
// and the platform refuses the same tree again. Any other ending names its own step,
// or none: null.
export function attemptNextStep({
  state,
  code,
  number,
  counted,
  budgetCredits,
}: EndedAttempt): string | null {
  const sendAgain =
    state === "out_of_budget" ||
    state === "out_of_time" ||
    (state === "failed" && (code === "fix_deadline" || failedOnOurSide(code)));
  if (!sendAgain) return null;
  if (usedTheRunsLastAttempt(number, counted)) return RUN_AGAIN;
  if (state === "out_of_budget" && (budgetCredits ?? 0) >= BUDGET_CREDITS_MAX) {
    return RUN_FEWER_SCENARIOS;
  }
  if (counted) return "Change the fix, then submit again.";
  return state === "out_of_budget"
    ? "Submit it again with a larger budget: fagi epoch submit --budget-credits."
    : "Submit it again with fagi epoch submit.";
}
