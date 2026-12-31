import { Stack } from "@mui/material";
import type { ReactNode } from "react";
import {
  useWatch,
  type Control,
  type UseFormSetValue,
  type UseFormTrigger,
} from "react-hook-form";
import { useAuthContext } from "src/auth/hooks";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import { replayBlockProps } from "src/utils/replay-block";
import type { AgentFormValues } from "../agentDefinitionSchema";
import {
  AUTH_METHODS_BY_PROVIDER,
  concurrencyFieldProps,
  isLiveKitProvider,
  VOICE_CHAT_PROVIDERS,
} from "../constants";
import { mediumLabelSx } from "./fieldStyles";
import FormTextInput from "./FormTextInput";

const authMethods: Record<string, { label: string; value: string }[]> =
  AUTH_METHODS_BY_PROVIDER;

interface FieldProps {
  control: Control<AgentFormValues>;
}

interface ProviderFieldProps extends FieldProps {
  setValue: UseFormSetValue<AgentFormValues>;
  label: string;
  placeholder: string;
  /** Runs when another provider is picked, before its fields are cleared. */
  onSwitch: (provider: string) => void;
}

export function ProviderField({
  control,
  setValue,
  label,
  placeholder,
  onSwitch,
}: ProviderFieldProps) {
  const current = useWatch({ control, name: "provider" });

  const switchTo = (provider: string) => {
    if (provider === current) return;
    onSwitch(provider);
    if (isLiveKitProvider(current)) {
      setValue("livekitUrl", "");
      setValue("livekitApiKey", "");
      setValue("livekitApiSecret", "");
      setValue("livekitAgentName", "");
      setValue("livekitConfigJson", {});
      setValue("livekitMaxConcurrency", 5);
    }
    // Another provider is reached at the person's own endpoint, so there is
    // nothing for us to place an outbound call from.
    if (provider === "others") setValue("inbound", true, { shouldDirty: true });
  };

  return (
    <FormSearchSelectFieldControl
      control={control}
      fieldName="provider"
      label={label}
      placeholder={placeholder}
      size="small"
      fullWidth
      required
      sx={mediumLabelSx}
      options={VOICE_CHAT_PROVIDERS}
      onChange={(event: { target: { value: string } }) =>
        switchTo(event.target.value)
      }
    />
  );
}

interface AuthenticationMethodFieldProps extends FieldProps {
  provider?: string;
  placeholder: string;
  required: boolean;
}

export const AuthenticationMethodField = ({
  control,
  provider,
  placeholder,
  required,
}: AuthenticationMethodFieldProps) => (
  <FormSearchSelectFieldControl
    control={control}
    fieldName="authenticationMethod"
    label="Authentication Method"
    placeholder={placeholder}
    size="small"
    fullWidth
    sx={mediumLabelSx}
    options={authMethods[provider ?? ""] || []}
    required={required}
  />
);

interface TypedCredentialProps extends FieldProps {
  trigger: UseFormTrigger<AgentFormValues>;
  placeholder: string;
  required: boolean;
  /** Runs after each change, once the field has been checked. */
  onTyped: () => void;
}

export const ProviderApiKeyField = ({
  control,
  trigger,
  placeholder,
  required,
  onTyped,
}: TypedCredentialProps) => (
  <FormTextInput
    control={control}
    fieldName="apiKey"
    fieldType="password"
    label="Provider API Key"
    placeholder={placeholder}
    required={required}
    size="small"
    fullWidth
    onChange={() => {
      trigger("apiKey");
      onTyped();
    }}
  />
);

export const AssistantIdField = ({
  control,
  trigger,
  placeholder,
  required,
  onTyped,
  disabled,
  helperText,
}: TypedCredentialProps & { disabled: boolean; helperText?: ReactNode }) => (
  <FormTextInput
    control={control}
    fieldName="assistantId"
    label="Assistant ID"
    placeholder={placeholder}
    required={required}
    disabled={disabled}
    size="small"
    fullWidth
    sx={mediumLabelSx}
    helperText={helperText}
    onChange={() => {
      trigger("assistantId");
      onTyped();
    }}
  />
);

export function MaxConcurrencyField({ control }: FieldProps) {
  const { orgLimit } = useAuthContext() as { orgLimit?: number };
  return (
    <FormTextInput
      control={control}
      fieldName="livekitMaxConcurrency"
      label="Max Concurrent Sessions"
      placeholder="5"
      type="number"
      size="small"
      fullWidth
      {...concurrencyFieldProps(orgLimit)}
    />
  );
}

/** The login of an agent reached at its own endpoint. */
export function OwnEndpointLoginFields({ control }: FieldProps) {
  const method = useWatch({ control, name: "authenticationMethod" });
  if (method === "basicAuth") {
    return (
      <Stack direction="row" spacing={1.5}>
        <FormTextInput
          control={control}
          fieldName="username"
          label="Username"
          placeholder="Add username"
          size="small"
          fullWidth
          required
        />
        <FormTextInput
          control={control}
          fieldName="password"
          label="Password"
          placeholder="Add password"
          size="small"
          fullWidth
          required
          {...replayBlockProps()}
        />
      </Stack>
    );
  }
  if (method === "bearerToken") {
    return (
      <FormTextInput
        control={control}
        fieldName="token"
        label="Token"
        required
        placeholder="Add token"
        size="small"
        fullWidth
        {...replayBlockProps()}
      />
    );
  }
  return null;
}
