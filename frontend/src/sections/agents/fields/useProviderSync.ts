import { useEffect, useRef, useState } from "react";
import {
  useWatch,
  type Control,
  type UseFormGetValues,
  type UseFormSetValue,
} from "react-hook-form";
import { useFetchAssistantFromProvider } from "src/api/agents/providerAssistant";
import type { AgentFormValues } from "../agentDefinitionSchema";

const TYPING_PAUSE_MS = 500;
const SYNCED_NOTE_MS = 2500;

/** The form seeds an empty string and the API gives null; blank is none too. */
export const hasProvider = (provider?: string | null): provider is string =>
  typeof provider === "string" && provider.trim() !== "";

interface ProviderSyncOptions {
  control: Control<AgentFormValues>;
  getValues: UseFormGetValues<AgentFormValues>;
  setValue: UseFormSetValue<AgentFormValues>;
  /** The saved agent being edited, whose key may be shown masked. */
  agentDefinitionId?: string;
  onSynced?: () => void;
  /** Without it, the app's own error toast reports a failed sync. */
  onFailed?: (error: unknown) => void;
}

/** Fills the form from the assistant its provider has for the typed keys. */
export function useProviderSync({
  control,
  getValues,
  setValue,
  agentDefinitionId,
  onSynced,
  onFailed,
}: ProviderSyncOptions) {
  const [showsSynced, setShowsSynced] = useState(false);
  const agentName = useWatch({ control, name: "agentName" });

  const { mutate, isPending } = useFetchAssistantFromProvider({
    onSuccess: (assistant) => {
      const edited = { shouldDirty: true };
      if (!agentName?.includes(String(assistant?.name))) {
        setValue("agentName", `${agentName} (${assistant?.name})`, edited);
      }
      setValue("assistantId", assistant?.assistant_id, edited);
      setValue("commitMessage", assistant?.commit_message ?? "", edited);
      setValue("description", assistant?.prompt ?? "", edited);
      setShowsSynced(true);
      onSynced?.();
    },
    onError: onFailed,
  });

  useEffect(() => {
    if (!showsSynced) return undefined;
    const timer = setTimeout(() => setShowsSynced(false), SYNCED_NOTE_MS);
    return () => clearTimeout(timer);
  }, [showsSynced]);

  const typingTimer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(typingTimer.current), []);

  const readRequest = () => {
    const { apiKey, assistantId, provider } = getValues();
    if (!apiKey || !assistantId) return null;
    return {
      api_key: apiKey,
      assistant_id: assistantId,
      provider,
      agent_id: agentDefinitionId,
    };
  };

  return {
    isSyncing: isPending,
    showsSynced: showsSynced && !isPending,
    hideSynced: () => setShowsSynced(false),
    /** What a sync would ask for now, or null while the key or ID is missing. */
    readRequest,
    sync: mutate,
    /** Call as a key or an ID is typed: syncs once the typing pauses. */
    syncSoon: () => {
      const request = readRequest();
      if (!request || !hasProvider(request.provider)) return;
      clearTimeout(typingTimer.current);
      typingTimer.current = setTimeout(() => mutate(request), TYPING_PAUSE_MS);
    },
  };
}
