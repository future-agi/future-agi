import React, { useState } from "react";
import { Box, Grid, Stack, Typography } from "@mui/material";
import PropTypes from "prop-types";
import { enqueueSnackbar } from "notistack";
import { formatDistanceToNow } from "date-fns";
import { useWatch } from "react-hook-form";
import { useParams } from "react-router";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import { languageOptions } from "src/components/agent-definitions/helper";
import CustomModelDropdownControl from "src/components/custom-model-dropdown/CustomModelDropdownControl";
import { ShowComponent } from "src/components/show";
import LanguageMultiSelect from "../CreateNewAgent/AgentBasicInfoStep/LanguageMultiSelect";
import { MODEL_TYPES } from "../../develop-detail/RunPrompt/common";
import {
  AGENT_TYPES,
  defaultAuthMethodForProvider,
  isLiveKitProvider,
  supportsConcurrency,
} from "../constants";
import {
  CallDirectionFields,
  CallTransportField,
  CountryCodeField,
} from "../fields/CallFields";
import { mediumLabelSx } from "../fields/fieldStyles";
import KnowledgeBaseField from "../fields/KnowledgeBaseField";
import { LiveKitManualCheck } from "../fields/LiveKitCheck";
import LiveKitCredentialFields from "../fields/LiveKitCredentialFields";
import { ObservabilityCheckbox } from "../fields/ObservabilityFields";
import { ProviderSyncButton, ProviderSyncStatus } from "../fields/ProviderSync";
import { useObservability } from "../fields/useObservability";
import { useFormLiveKitCheck } from "../fields/useLiveKitCheck";
import { hasProvider, useProviderSync } from "../fields/useProviderSync";
import {
  AssistantIdField,
  AuthenticationMethodField,
  MaxConcurrencyField,
  OwnEndpointLoginFields,
  ProviderApiKeyField,
  ProviderField,
} from "../fields/VoiceProviderFields";
import ProviderConnectionHealth from "./ProviderConnectionHealth.jsx";

// Moving between these keeps the typed key. "bland" is left out on purpose: its
// key is sent on its own, not as a Bearer token, so it never carries over.
const BEARER_KEY_PROVIDERS = [
  "vapi",
  "retell",
  "elevenlabs",
  "livekit",
  "livekit_bridge",
];

const EditAgentDetails = ({
  control,
  errors,
  trigger,
  setValue,
  getValues,
  clearErrors,
  agentKind,
}) => {
  const isSourceAgent = agentKind === "source";
  const { agentDefinitionId } = useParams();
  const [lastSyncedAt, setLastSyncedAt] = useState(null);
  const [agentType, provider, inbound] = useWatch({
    control,
    name: ["agentType", "provider", "inbound"],
  });
  const isVoice = agentType === AGENT_TYPES.VOICE;
  const isLiveKit = isLiveKitProvider(provider);
  const isOwnEndpoint = provider === "others";
  const usesProviderKeys = !isOwnEndpoint && !isLiveKit;

  const observability = useObservability({
    control,
    setValue,
    isSourceAgent,
    keepsSaved: true,
  });
  const sync = useProviderSync({
    control,
    getValues,
    setValue,
    agentDefinitionId,
    onSynced: () => setLastSyncedAt(new Date()),
  });
  const livekitCheck = useFormLiveKitCheck(control, agentDefinitionId);
  const observesProvider = !isSourceAgent && observability.isOn;
  const keysRequired = observesProvider || inbound === false;

  const switchProvider = (nextProvider) => {
    // Providers with only one selectable method get it preselected, so the
    // required field is never left empty after a switch.
    const nextAuthMethod = defaultAuthMethodForProvider(nextProvider);
    const keepsKey =
      BEARER_KEY_PROVIDERS.includes(provider) &&
      BEARER_KEY_PROVIDERS.includes(nextProvider);
    if (nextAuthMethod || !keepsKey) {
      setValue("authenticationMethod", nextAuthMethod);
    }
    if (!keepsKey) setValue("apiKey", "");
  };

  const syncWithProvider = async () => {
    const request = sync.readRequest();
    if (!request) {
      enqueueSnackbar({
        message: "Please add a valid API key and assistant ID",
        variant: "warning",
      });
      return;
    }
    if (await trigger(["apiKey", "assistantId"])) sync.sync(request);
  };

  return (
    <Box>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 3 }}>
        {/* Agent Name and Description */}
        <Box display="flex" flexDirection="column" gap={3}>
          <Box display="flex" flexDirection="column" gap={3}>
            <FormTextFieldV2
              label="Agent Name"
              required
              control={control}
              fieldName="agentName"
              placeholder="Enter agent name"
              size="small"
              fullWidth
              sx={mediumLabelSx}
            />
            <FormSearchSelectFieldControl
              control={control}
              fieldName="agentType"
              label="Agent type"
              required
              placeholder="Select agent type"
              size="small"
              fullWidth
              disabled={true}
              sx={mediumLabelSx}
              options={[
                {
                  label: "Voice",
                  value: "voice",
                },
                {
                  label: "Chat",
                  value: "text",
                },
              ]}
            />
            <ShowComponent condition={agentType === AGENT_TYPES.CHAT}>
              <CustomModelDropdownControl
                control={control}
                fieldName="model"
                label="Model Used"
                fullWidth
                searchDropdown
                size="small"
                inputSx={{
                  "&.MuiInputLabel-root, .MuiInputLabel-shrink": {
                    fontWeight: "fontWeightMedium",
                    color: "text.disabled",
                  },
                  "&.Mui-focused.MuiInputLabel-shrink": {
                    color: "text.disabled",
                  },
                  "& .MuiInputLabel-root.Mui-focused": {
                    color: "text.secondary",
                  },
                }}
                showIcon
                requireUserApiKey={false}
                modelObjectKey={"modelDetails"}
                extraParams={{ model_type: MODEL_TYPES.LLM }}
              />
            </ShowComponent>
          </Box>
          <Box>
            <LanguageMultiSelect
              control={control}
              fieldName="languages"
              label="Select language"
              placeholder="Select language"
              size="small"
              required
              options={languageOptions.map((option) => ({
                label: option.label,
                id: option.value,
              }))}
              fullWidth
              dropDownMaxHeight={250}
              helperText={
                <Typography
                  typography={"s3"}
                  color={"text.primary"}
                  fontWeight={"fontWeightRegular"}
                >
                  Select the languages in which your agent can converse in
                </Typography>
              }
            />
          </Box>
        </Box>
        {/* Provider, its credentials, and the prompt */}
        <Box display="flex" flexDirection="column" gap={3}>
          <ShowComponent condition={isVoice}>
            <ProviderField
              control={control}
              setValue={setValue}
              label="Provider"
              placeholder="Select Provider"
              onSwitch={switchProvider}
            />
            {usesProviderKeys && (
              <>
                <AssistantIdField
                  control={control}
                  trigger={trigger}
                  placeholder="asst_xxx"
                  required={keysRequired}
                  disabled={sync.isSyncing}
                  onTyped={sync.syncSoon}
                />
                <AuthenticationMethodField
                  control={control}
                  provider={provider}
                  placeholder="Select authentication method"
                  required={observesProvider}
                />
                <Stack direction="column" gap={0.75}>
                  <Stack direction="row" alignItems="center" gap={2}>
                    <ProviderApiKeyField
                      control={control}
                      trigger={trigger}
                      placeholder="Enter API key"
                      required={keysRequired}
                      onTyped={sync.syncSoon}
                    />
                    {/* A repo or upload agent has no provider, so nothing to sync with. */}
                    {hasProvider(provider) && (
                      <ProviderSyncButton
                        isSyncing={sync.isSyncing}
                        onClick={syncWithProvider}
                      />
                    )}
                  </Stack>
                  <ProviderSyncStatus provider={provider} {...sync} />
                </Stack>
              </>
            )}
          </ShowComponent>
          {isLiveKit && (
            <LiveKitCredentialFields
              control={control}
              required={!isSourceAgent}
            >
              <LiveKitManualCheck
                control={control}
                required={!isSourceAgent}
                check={livekitCheck}
              />
            </LiveKitCredentialFields>
          )}
          {supportsConcurrency(provider) && (
            <MaxConcurrencyField control={control} />
          )}
          {isOwnEndpoint && <OwnEndpointLoginFields control={control} />}
          <KnowledgeBaseField control={control} />
          <Box>
            <FormTextFieldV2
              label="Prompt/Chains"
              required={!isSourceAgent}
              control={control}
              fieldName="description"
              placeholder="Describe the agent's purpose and functions"
              helperText={
                lastSyncedAt &&
                `Last synced with ${provider} ${formatDistanceToNow(lastSyncedAt)} ago`
              }
              multiline
              rows={3}
              size="small"
              fullWidth
              sx={mediumLabelSx}
            />
          </Box>
        </Box>
        <ShowComponent condition={isVoice}>
          <CallTransportField
            control={control}
            setValue={setValue}
            clearErrors={clearErrors}
          >
            <Box>
              <Grid container spacing={2} alignItems="flex-start">
                <Grid item>
                  <CountryCodeField
                    control={control}
                    placeholder="Select country code"
                    required
                    sx={mediumLabelSx}
                  />
                </Grid>
                <Grid item xs>
                  <FormTextFieldV2
                    control={control}
                    label="Contact Number"
                    required
                    fieldName="contactNumber"
                    placeholder="Phone Number"
                    size="small"
                    fullWidth
                    error={!!errors.contactNumber}
                    helperText={errors.contactNumber?.message}
                    sx={mediumLabelSx}
                    onChange={() => trigger("contactNumber")}
                  />
                </Grid>
              </Grid>
            </Box>
          </CallTransportField>
          <Stack spacing={1}>
            <CallDirectionFields
              control={control}
              setValue={setValue}
              trigger={trigger}
            />
          </Stack>
        </ShowComponent>
        <ShowComponent
          condition={isSourceAgent || (isVoice && usesProviderKeys)}
        >
          <ObservabilityCheckbox
            control={control}
            trigger={trigger}
            observability={observability}
          >
            {!isSourceAgent && (
              <ProviderConnectionHealth agentDefinitionId={agentDefinitionId} />
            )}
          </ObservabilityCheckbox>
        </ShowComponent>
      </Box>
    </Box>
  );
};

EditAgentDetails.propTypes = {
  control: PropTypes.object,
  errors: PropTypes.object,
  setValue: PropTypes.func,
  getValues: PropTypes.func,
  trigger: PropTypes.func,
  clearErrors: PropTypes.func,
  agentKind: PropTypes.string,
};

export default EditAgentDetails;
