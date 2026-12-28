import type { ReactNode } from "react";
import type { Control } from "react-hook-form";
import type { AgentFormValues } from "../agentDefinitionSchema";
import FormTextInput from "./FormTextInput";

interface LiveKitCredentialFieldsProps {
  control: Control<AgentFormValues>;
  required: boolean;
  urlHelperText?: string;
  /** The agent's name and the check of these credentials. */
  children: ReactNode;
}

export default function LiveKitCredentialFields({
  control,
  required,
  urlHelperText,
  children,
}: LiveKitCredentialFieldsProps) {
  // The URL stays as typed, wss:// included: the server reads either scheme,
  // and rewriting it while someone types would move their cursor.
  return (
    <>
      <FormTextInput
        control={control}
        fieldName="livekitUrl"
        label="LiveKit Server URL"
        placeholder="https://your-project.livekit.cloud"
        helperText={urlHelperText}
        required={required}
        fullWidth
        size="small"
      />
      <FormTextInput
        control={control}
        fieldName="livekitApiKey"
        label="LiveKit API Key"
        placeholder="APIxxxxxxxxxxxxxxxx"
        type="password"
        autoComplete="new-password"
        required={required}
        fullWidth
        size="small"
      />
      <FormTextInput
        control={control}
        fieldName="livekitApiSecret"
        label="LiveKit API Secret"
        placeholder="Paste the secret you copied when creating the key"
        type="password"
        autoComplete="new-password"
        required={required}
        fullWidth
        size="small"
      />
      {children}
      <FormTextInput
        control={control}
        fieldName="livekitConfigJson"
        label="Room Config JSON (Optional)"
        placeholder='{"key": "value"}'
        fullWidth
        size="small"
        multiline
        rows={6}
      />
    </>
  );
}
