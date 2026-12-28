import { useMutation } from "@tanstack/react-query";
import type { FetchAssistantResponseApi } from "src/generated/api-contracts/api.schemas";
import axios, { endpoints } from "src/utils/axios";

interface ProviderKey {
  provider?: string;
  apiKey?: string;
  agentDefinitionId?: string;
}

const agentRef = (agentDefinitionId?: string) =>
  agentDefinitionId ? { agent_id: agentDefinitionId } : {};

/** Rejects when the provider refuses the key. */
export const verifyProviderApiKey = ({
  provider,
  apiKey,
  agentDefinitionId,
}: ProviderKey) =>
  axios.post(endpoints.agentDefinitions.verifyApiKey, {
    provider,
    api_key: apiKey,
    ...agentRef(agentDefinitionId),
  });

/** Rejects when the provider has no such assistant for the key. */
export const verifyProviderAssistant = ({
  provider,
  apiKey,
  assistantId,
  agentDefinitionId,
}: ProviderKey & { assistantId?: string }) =>
  axios.post(endpoints.agentDefinitions.verifyAssistantId, {
    provider,
    api_key: apiKey,
    assistant_id: assistantId,
    ...agentRef(agentDefinitionId),
  });

interface AssistantRequest {
  api_key: string;
  assistant_id: string;
  provider?: string;
  agent_id?: string;
}

/**
 * Reads an assistant from its provider. `onSuccess` and `onError` also run
 * when the step that asked has closed: the wizard keeps its form open, so the
 * answer still belongs in it.
 */
export function useFetchAssistantFromProvider({
  onSuccess,
  onError,
}: {
  onSuccess: (assistant: FetchAssistantResponseApi | undefined) => void;
  onError?: (error: unknown) => void;
}) {
  return useMutation({
    mutationFn: async (request: AssistantRequest) =>
      (
        await axios.post<{ result?: FetchAssistantResponseApi }>(
          endpoints.agentDefinitions.fetchAssistantFromProvider,
          request,
        )
      ).data?.result,
    onSuccess,
    onError,
    meta: { errorHandled: Boolean(onError) },
  });
}
