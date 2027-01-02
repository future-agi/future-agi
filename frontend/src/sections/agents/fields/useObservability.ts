import { useEffect, useRef } from "react";
import { useWatch, type Control, type UseFormSetValue } from "react-hook-form";
import { useCapabilities } from "src/hooks/useCapabilities";
import type { AgentFormValues } from "../agentDefinitionSchema";

const UNKNOWN =
  "Unable to verify whether provider-import observability is enabled on this deployment";
const UNAVAILABLE =
  "Provider-import observability is unavailable on this deployment";
const HOW_TO_ENABLE =
  "Enable COLLECTOR_SERVICE_GRANTS_ENABLED=true in the backend environment to pull calls into Observe, or instrument your voice app directly with traceAI.";

interface ObservabilityOptions {
  control: Control<AgentFormValues>;
  setValue: UseFormSetValue<AgentFormValues>;
  /** A code agent reports its own calls, so it needs no provider keys. */
  isSourceAgent?: boolean;
  /**
   * Leaves a saved agent's observability on where it can't be turned on:
   * import that is already on keeps running, so a save must not turn it off.
   */
  keepsSaved?: boolean;
}

/**
 * Whether this agent's calls can be pulled into Observe. Turns the switch off
 * when they no longer can, whichever provider's fields are on screen.
 */
export function useObservability({
  control,
  setValue,
  isSourceAgent = false,
  keepsSaved = false,
}: ObservabilityOptions) {
  const [isOn, apiKey, assistantId] = useWatch({
    control,
    name: ["observabilityEnabled", "apiKey", "assistantId"],
  });
  const { data: capabilities, isLoading, isError } = useCapabilities();
  const canImport =
    !isSourceAgent &&
    !isLoading &&
    !isError &&
    capabilities?.voice_provider_import_enabled === true;
  const isUnavailable = !isSourceAgent && !isLoading && !canImport;
  const hasKeys = Boolean(apiKey && assistantId);

  // True while the form itself keeps import off because the API key or the
  // assistant id was emptied.
  const offForEmptyField = useRef(false);

  useEffect(() => {
    if (isSourceAgent) return;
    const savedOn =
      keepsSaved && control._defaultValues.observabilityEnabled === true;
    const fieldEmpty = !hasKeys;
    if (isOn) {
      offForEmptyField.current = fieldEmpty;
      if (fieldEmpty || (isUnavailable && !savedOn)) {
        setValue("observabilityEnabled", false);
      }
      return;
    }
    // Where import can't be turned on, the checkbox is disabled: replacing
    // the key must give a saved import back, or the save would end it.
    if (offForEmptyField.current && !fieldEmpty && savedOn && isUnavailable) {
      setValue("observabilityEnabled", true);
    }
  }, [
    control,
    hasKeys,
    isOn,
    isSourceAgent,
    isUnavailable,
    keepsSaved,
    setValue,
  ]);

  const reason = isError ? UNKNOWN : UNAVAILABLE;
  return {
    isOn: Boolean(isOn),
    /** This deployment pulls calls in from voice providers. */
    canImport,
    canEnable: isSourceAgent || (canImport && hasKeys),
    /** Why it can't be used here, short for a tooltip; null when it can. */
    unavailableReason: isUnavailable ? reason : null,
    unavailableNote: isError ? `${reason}.` : `${reason}. ${HOW_TO_ENABLE}`,
  };
}

export type Observability = ReturnType<typeof useObservability>;
