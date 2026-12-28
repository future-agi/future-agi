import { useEffect } from "react";
import { useWatch, type Control, type UseFormSetValue } from "react-hook-form";
import { useLivekitCheck } from "src/api/agents/livekitCheck";
import type { AgentFormValues } from "../agentDefinitionSchema";
import { isLiveKitProvider } from "../constants";

const AUTO_CHECK_DELAY_MS = 1500;

/**
 * Checks the form's LiveKit credentials. Call it from the form, not from the
 * LiveKit fields, so that the answer is kept while another provider is picked.
 */
export function useFormLiveKitCheck(
  control: Control<AgentFormValues>,
  /** The saved agent being edited, whose secret may be shown masked. */
  agentDefinitionId?: string,
) {
  const [livekitUrl, livekitApiKey, livekitApiSecret, livekitAgentName] =
    useWatch({
      control,
      name: [
        "livekitUrl",
        "livekitApiKey",
        "livekitApiSecret",
        "livekitAgentName",
      ],
    });
  const check = useLivekitCheck({
    livekitUrl,
    livekitApiKey,
    livekitApiSecret,
    livekitAgentName,
    agentDefinitionId,
  });
  const hasKeys = Boolean(livekitUrl && livekitApiKey && livekitApiSecret);
  return { ...check, hasKeys, hasAgentName: Boolean(livekitAgentName) };
}

export type FormLiveKitCheck = ReturnType<typeof useFormLiveKitCheck>;

/** Also checks by itself, once the credentials are filled and typing pauses. */
export function useAutoLiveKitCheck(
  control: Control<AgentFormValues>,
  setValue: UseFormSetValue<AgentFormValues>,
) {
  const provider = useWatch({ control, name: "provider" });
  const check = useFormLiveKitCheck(control);
  const { status, run, hasKeys, hasAgentName } = check;
  const canCheck = isLiveKitProvider(provider) && hasKeys && hasAgentName;

  // `run` changes with the credentials, so each edit restarts the wait.
  useEffect(() => {
    if (!canCheck || status !== "idle") return undefined;
    const timer = setTimeout(run, AUTO_CHECK_DELAY_MS);
    return () => clearTimeout(timer);
  }, [canCheck, status, run]);

  // The wizard's Next button reads this from the form.
  useEffect(() => {
    setValue("_livekitCredentialsValid", status === "valid");
  }, [status, setValue]);

  return check;
}
