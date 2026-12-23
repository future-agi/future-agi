import { useCallback } from "react";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export interface LivekitCredentials {
  livekitUrl?: string;
  livekitApiKey?: string;
  livekitApiSecret?: string;
  livekitAgentName?: string;
  agentDefinitionId?: string;
}

interface LivekitCheckResult {
  valid: boolean;
  error?: string;
}

export type LivekitCheckStatus = "idle" | "validating" | "valid" | "invalid";

const FALLBACK_ERROR = "Validation failed";

const failureMessage = (failure: unknown): string => {
  const { response, message } = (failure ?? {}) as {
    response?: { data?: { error?: string } };
    message?: string;
  };
  return response?.data?.error || message || FALLBACK_ERROR;
};

// A refused or failed check is an answer to show beside the fields, so it
// resolves instead of rejecting.
async function checkLivekitCredentials({
  livekitUrl,
  livekitApiKey,
  livekitApiSecret,
  livekitAgentName,
  agentDefinitionId,
}: LivekitCredentials): Promise<LivekitCheckResult> {
  try {
    const { data } = await axios.post(
      endpoints.runTests.validateLiveKitCredentials,
      {
        livekit_url: livekitUrl,
        api_key: livekitApiKey,
        api_secret: livekitApiSecret,
        agent_name: livekitAgentName,
        ...(agentDefinitionId
          ? { agent_definition_id: agentDefinitionId }
          : {}),
      },
    );
    const result = data?.result || data;
    if (result?.valid) return { valid: true };
    return { valid: false, error: result?.error || FALLBACK_ERROR };
  } catch (failure) {
    return { valid: false, error: failureMessage(failure) };
  }
}

const sameCredentials = (a: LivekitCredentials, b: LivekitCredentials) =>
  a.livekitUrl === b.livekitUrl &&
  a.livekitApiKey === b.livekitApiKey &&
  a.livekitApiSecret === b.livekitApiSecret &&
  a.livekitAgentName === b.livekitAgentName &&
  a.agentDefinitionId === b.agentDefinitionId;

/**
 * Checks LiveKit credentials against their server. The status and error only
 * ever describe the credentials passed in: once one of them changes, the
 * answer for the old ones is no longer shown.
 */
export function useLivekitCheck({
  livekitUrl,
  livekitApiKey,
  livekitApiSecret,
  livekitAgentName,
  agentDefinitionId,
}: LivekitCredentials) {
  const { mutate, variables, data, isPending } = useMutation({
    mutationFn: checkLivekitCredentials,
    // Its variables hold a secret: drop them once nothing observes it.
    gcTime: 0,
  });

  const run = useCallback(
    () =>
      mutate({
        livekitUrl,
        livekitApiKey,
        livekitApiSecret,
        livekitAgentName,
        agentDefinitionId,
      }),
    [
      mutate,
      livekitUrl,
      livekitApiKey,
      livekitApiSecret,
      livekitAgentName,
      agentDefinitionId,
    ],
  );

  const checkedThese =
    variables !== undefined &&
    sameCredentials(variables, {
      livekitUrl,
      livekitApiKey,
      livekitApiSecret,
      livekitAgentName,
      agentDefinitionId,
    });

  let status: LivekitCheckStatus = "idle";
  if (checkedThese && isPending) status = "validating";
  else if (checkedThese && data) status = data.valid ? "valid" : "invalid";

  return { status, error: checkedThese ? data?.error ?? "" : "", run };
}
