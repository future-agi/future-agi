import { Box, Grid } from "@mui/material";
import React from "react";
import { useFormContext, useWatch } from "react-hook-form";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  AGENT_TYPES,
  defaultAuthMethodForProvider,
  isLiveKitProvider,
  supportsConcurrency,
} from "../../constants";
import CreateNewAgentCards from "../../CreateNewAgentCards";
import {
  CallDirectionFields,
  CallTransportField,
  CountryCodeField,
} from "../../fields/CallFields";
import { mediumLabelSx } from "../../fields/fieldStyles";
import { LiveKitAutoCheck } from "../../fields/LiveKitCheck";
import LiveKitCredentialFields from "../../fields/LiveKitCredentialFields";
import { ObservabilityCard } from "../../fields/ObservabilityFields";
import { ProviderSyncStatus } from "../../fields/ProviderSync";
import { useAutoLiveKitCheck } from "../../fields/useLiveKitCheck";
import { useObservability } from "../../fields/useObservability";
import { useProviderSync } from "../../fields/useProviderSync";
import {
  AssistantIdField,
  AuthenticationMethodField,
  MaxConcurrencyField,
  OwnEndpointLoginFields,
  ProviderApiKeyField,
  ProviderField,
} from "../../fields/VoiceProviderFields";
import AddHeadersSection from "../AddHeadersSection";

export default function AgentVoiceForm() {
  const { control, getValues, setValue, clearErrors, trigger, setError } =
    useFormContext();
  const [agentType, provider, authenticationMethod, inbound] = useWatch({
    control,
    name: ["agentType", "provider", "authenticationMethod", "inbound"],
  });
  const isLiveKit = isLiveKitProvider(provider);
  const isOwnEndpoint = provider === "others";

  const observability = useObservability({ control, setValue });
  const sync = useProviderSync({
    control,
    getValues,
    setValue,
    onSynced: () => clearErrors("assistantId"),
    onFailed: (error) => {
      // Show the backend's reason (timeout, rejected key, unknown ID) only
      // when it is one the backend wrote for users; anything else (500
      // envelopes, proxy bodies) falls back to the generic message.
      const reason = getSafeActionErrorMessage(
        error,
        `Syncing with ${provider} failed, Recheck the ID `,
      );
      setError("assistantId", { type: "manual", message: reason });
    },
  });
  const livekitCheck = useAutoLiveKitCheck(control, setValue);
  const keysRequired = observability.isOn || inbound === false;

  const switchProvider = (nextProvider) => {
    // Providers with only one selectable method get it preselected, so the
    // required field is never left empty after a switch.
    setValue(
      "authenticationMethod",
      defaultAuthMethodForProvider(nextProvider),
    );
    setValue("apiKey", "");
    setValue("assistantId", "");
    clearErrors(["apiKey", "assistantId"]);
    sync.hideSynced();
  };

  return (
    <>
      <Box display="flex" flexDirection="column" gap={2}>
        <ProviderField
          control={control}
          setValue={setValue}
          label="Voice/Chat Provider"
          placeholder="Select the provider powering your agent"
          onSwitch={switchProvider}
        />
        {!isOwnEndpoint && !isLiveKit && (
          <>
            <AuthenticationMethodField
              control={control}
              provider={provider}
              placeholder="Add authentication method to communicate with the provider"
              required={observability.isOn}
            />
            <ProviderApiKeyField
              control={control}
              trigger={trigger}
              placeholder="Enter your provider’s API key to authenticate the agent"
              required={keysRequired}
              onTyped={sync.syncSoon}
            />
            <AssistantIdField
              control={control}
              trigger={trigger}
              placeholder="Enter the Assistant ID to sync from your provider"
              required={keysRequired}
              disabled={sync.isSyncing}
              onTyped={sync.syncSoon}
              helperText={
                <Box>
                  <ProviderSyncStatus provider={provider} {...sync} />
                </Box>
              }
            />
            <ObservabilityCard
              control={control}
              trigger={trigger}
              observability={observability}
            />
          </>
        )}
        {isLiveKit && (
          <LiveKitCredentialFields
            control={control}
            required
            urlHelperText="Paste your LiveKit project URL — wss:// works too."
          >
            <LiveKitAutoCheck control={control} check={livekitCheck} />
          </LiveKitCredentialFields>
        )}
        {supportsConcurrency(provider) && (
          <MaxConcurrencyField control={control} />
        )}
        {isOwnEndpoint && <OwnEndpointLoginFields control={control} />}
        {agentType === AGENT_TYPES.CHAT &&
          authenticationMethod === "api_key" && (
            <AddHeadersSection control={control} />
          )}
      </Box>
      <CreateNewAgentCards
        title="Contact Information"
        subtitle="Choose how test calls reach the agent."
      >
        <Box display="flex" flexDirection="column" gap={3}>
          <CallTransportField
            control={control}
            setValue={setValue}
            clearErrors={clearErrors}
          >
            <Grid container spacing={2} alignItems="flex-start">
              <Grid item xs={3.5}>
                <CountryCodeField
                  control={control}
                  placeholder="+1"
                  fullWidth
                />
              </Grid>
              <Grid item xs={8.5}>
                <FormTextFieldV2
                  control={control}
                  label="Contact Number"
                  type="number"
                  fieldName="contactNumber"
                  placeholder="Number to call for the simulation"
                  required
                  size="small"
                  fullWidth
                  sx={mediumLabelSx}
                />
              </Grid>
            </Grid>
          </CallTransportField>
          <CallDirectionFields
            control={control}
            setValue={setValue}
            trigger={trigger}
            noteSx={{ mt: 1 }}
          />
        </Box>
      </CreateNewAgentCards>
    </>
  );
}
