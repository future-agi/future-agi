import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Box,
  Typography,
  Grid,
  Stack,
  Button,
  ToggleButton,
  ToggleButtonGroup,
} from "@mui/material";
import PropTypes from "prop-types";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import { FormCheckboxField } from "src/components/FormCheckboxField";
import Image from "src/components/image";
import {
  languageOptions,
  pinCodeOptions,
} from "src/components/agent-definitions/helper";
import { useKnowledgeBaseList } from "src/api/knowledge-base/files";
import { useParams } from "react-router";
import SwitchField from "src/components/Switch/SwitchField";
import LanguageMultiSelect from "../CreateNewAgent/AgentBasicInfoStep/LanguageMultiSelect";
import { useWatch } from "react-hook-form";
import {
  AGENT_TYPES,
  AUTH_METHODS_BY_PROVIDER,
  defaultAuthMethodForProvider,
  VOICE_CHAT_PROVIDERS,
  INBOUND_OUTBOUND_COPY,
  TARGET_SPEAKS_FIRST_COPY,
  VOICE_TRANSPORT,
  VOICE_TRANSPORT_COPY,
  isLiveKitProvider,
  supportsConcurrency,
  concurrencyFieldProps,
  validateLiveKitCredentials,
} from "../constants";
import { ShowComponent } from "src/components/show";
import CustomTooltip from "src/components/tooltip";
import { enqueueSnackbar } from "notistack";
import SvgColor from "src/components/svg-color";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { spin } from "../../../animations/animations";
import { formatDistanceToNow } from "date-fns";
import CustomModelDropdownControl from "src/components/custom-model-dropdown/CustomModelDropdownControl";
import { MODEL_TYPES } from "../../develop-detail/RunPrompt/common";
import { useAuthContext } from "src/auth/hooks";
import { useCapabilities } from "src/hooks/useCapabilities";
import ProviderConnectionHealth from "./ProviderConnectionHealth.jsx";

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
  const { orgLimit } = useAuthContext();
  const { agentDefinitionId } = useParams();
  const [lastFetchedAt, setLastFetchedAt] = useState(null);
  const [showSyncSuccess, setShowSyncSuccess] = useState(false);
  const syncSuccessTimeoutRef = useRef(null);
  const apiKey = useWatch({
    control,
    name: "apiKey",
    defaultValue: getValues("apiKey"),
  });
  const agentName = useWatch({
    control,
    name: "agentName",
    defaultValue: getValues("agentName"),
  });
  const voiceTransport = useWatch({
    control,
    name: "voiceTransport",
    defaultValue: getValues("voiceTransport") || VOICE_TRANSPORT.WEBRTC,
  });
  const assistantId = useWatch({
    control,
    name: "assistantId",
    defaultValue: getValues("assistantId"),
  });
  const observabilityEnabled = useWatch({
    control,
    name: "observabilityEnabled",
    defaultValue: getValues("observabilityEnabled"),
  });
  const selectedProvider = useWatch({
    control,
    name: "provider",
    defaultValue: getValues("provider"),
  });

  const authenticationMethod = useWatch({
    control,
    name: "authenticationMethod",
    defaultValue: getValues("authenticationMethod"),
  });

  const agentType = useWatch({
    control,
    name: "agentType",
    defaultValue: getValues("agentType"),
  });

  const inbound = useWatch({
    control,
    name: "inbound",
    defaultValue: getValues("inbound"),
  });

  // LiveKit credential validation
  const livekitUrl = useWatch({ control, name: "livekitUrl" });
  const livekitApiKey = useWatch({ control, name: "livekitApiKey" });
  const livekitApiSecret = useWatch({ control, name: "livekitApiSecret" });
  const livekitAgentName = useWatch({ control, name: "livekitAgentName" });
  const [livekitValidation, setLivekitValidation] = useState("idle");
  const [livekitValidationError, setLivekitValidationError] = useState("");

  const validateLivekitCredentials = async () => {
    setLivekitValidation("validating");
    setLivekitValidationError("");
    const result = await validateLiveKitCredentials({
      livekitUrl,
      livekitApiKey,
      livekitApiSecret,
      livekitAgentName,
      agentDefinitionId,
    });
    if (result.valid) {
      setLivekitValidation("valid");
    } else {
      setLivekitValidation("invalid");
      setLivekitValidationError(result.error);
    }
  };

  const { mutate, isPending } = useMutation({
    /**
     *
     * @param {Object} data
     * @returns
     */
    mutationFn: (data) =>
      axios.post(endpoints.agentDefinitions.fetchAssistantFromProvider, data),
    onSuccess: (data) => {
      const providerData = data?.data?.result;
      if (!agentName?.includes(providerData?.name)) {
        setValue("agentName", `${agentName} (${providerData?.name})`, {
          shouldDirty: true,
        });
      }
      setValue("assistantId", providerData?.assistant_id, {
        shouldDirty: true,
      });
      setValue("commitMessage", providerData?.commit_message, {
        shouldDirty: true,
      });
      setValue("description", providerData?.prompt, { shouldDirty: true });
      setLastFetchedAt(new Date());
      setShowSyncSuccess(true);
    },
  });

  useEffect(() => {
    if (showSyncSuccess) {
      if (syncSuccessTimeoutRef.current) {
        clearTimeout(syncSuccessTimeoutRef.current);
      }
      syncSuccessTimeoutRef.current = setTimeout(() => {
        setShowSyncSuccess(false);
      }, 2500);
    }

    return () => {
      if (syncSuccessTimeoutRef.current) {
        clearTimeout(syncSuccessTimeoutRef.current);
      }
    };
  }, [showSyncSuccess]);

  const debounceTimeoutRef = useRef(null);

  const debouncedMutate = useCallback(
    (data) => {
      if (debounceTimeoutRef.current) {
        clearTimeout(debounceTimeoutRef.current);
      }
      debounceTimeoutRef.current = setTimeout(() => {
        mutate(data);
      }, 500);
    },
    [mutate],
  );

  useEffect(() => {
    return () => {
      if (debounceTimeoutRef.current) {
        clearTimeout(debounceTimeoutRef.current);
      }
    };
  }, []);

  const handleSyncWithProvider = async () => {
    if (!apiKey || !assistantId) {
      enqueueSnackbar({
        message: "Please add a valid API key and assistant ID",
        variant: "warning",
      });
      return;
    }
    const isValid = await trigger(["apiKey", "assistantId"]);
    if (isValid) {
      mutate({
        api_key: apiKey,
        assistant_id: assistantId,
        provider: provider,
        agent_id: agentDefinitionId,
      });
    }
  };

  const {
    data: capabilities,
    isLoading: isLoadingCapabilities,
    isError: isCapabilitiesError,
  } = useCapabilities();
  const voiceProviderImportEnabled =
    !isLoadingCapabilities &&
    !isCapabilitiesError &&
    capabilities?.voice_provider_import_enabled === true;
  const voiceProviderImportUnavailable =
    !isSourceAgent && !isLoadingCapabilities && !voiceProviderImportEnabled;

  const canEnableObservability =
    isSourceAgent ||
    (voiceProviderImportEnabled && Boolean(apiKey && assistantId));
  const keysRequired = inbound === false;
  // "others" provider brings its own endpoint, so outbound has no
  // meaning (nothing to call). Lock the toggle to inbound.
  const outboundLocked = selectedProvider === "others";
  // The form seeds an empty string, the API gives null, and a blank string is
  // no provider either.
  const hasProvider =
    typeof selectedProvider === "string" && selectedProvider.trim() !== "";

  const { data: knowledgeBaseList } = useKnowledgeBaseList("", null);

  const provider = useWatch({
    control,
    name: "provider",
  });

  const knowledgeBaseOptions = useMemo(
    () =>
      (knowledgeBaseList || []).map(({ id, name }) => ({
        label: name,
        value: id,
      })),
    [knowledgeBaseList],
  );

  useEffect(() => {
    // A code agent has no key or assistant id to wait for.
    if (isSourceAgent) return;
    // Import that is already on keeps running on this deployment, so saving
    // the form must not turn it off; only turning it on is unavailable.
    const savedOn = control?._defaultValues?.observabilityEnabled === true;
    if (
      observabilityEnabled &&
      (!apiKey || !assistantId || (voiceProviderImportUnavailable && !savedOn))
    ) {
      setValue("observabilityEnabled", false);
    }
  }, [
    apiKey,
    assistantId,
    control,
    isSourceAgent,
    observabilityEnabled,
    setValue,
    voiceProviderImportUnavailable,
  ]);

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
              sx={{
                "& .MuiInputLabel-root": {
                  fontWeight: 500,
                },
              }}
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
              sx={{
                "& .MuiInputLabel-root": {
                  fontWeight: 500,
                },
              }}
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
        {/* Assistant ID and Provider */}
        <Box display="flex" flexDirection="column" gap={3}>
          <ShowComponent condition={agentType === AGENT_TYPES.VOICE}>
            <FormSearchSelectFieldControl
              fieldName="provider"
              control={control}
              placeholder="Select Provider"
              label="Provider"
              fullWidth
              required
              size="small"
              options={VOICE_CHAT_PROVIDERS}
              sx={{
                "& .MuiInputLabel-root": {
                  fontWeight: 500,
                },
              }}
              onChange={(e) => {
                const value = e.target.value;
                const mainProviders = [
                  "vapi",
                  "retell",
                  "elevenlabs",
                  "livekit",
                  "livekit_bridge",
                ];
                // "bland" is intentionally excluded: its raw-authorization key
                // is distinct from these Bearer providers, so switching into or
                // out of Bland must clear the key rather than carry a stale one.

                // Clear authenticationMethod only if switching to or from "others"
                const isPrevMain = mainProviders.includes(selectedProvider);
                const isNextMain = mainProviders.includes(value);

                if (value !== selectedProvider) {
                  // Providers with only one selectable method get it
                  // preselected, so the required field is never left empty
                  // after a switch.
                  const nextAuthMethod = defaultAuthMethodForProvider(value);
                  if (isPrevMain && isNextMain) {
                    // between vapi/retell/elevenlabs → keep the key, but
                    // realign the method to the provider now selected
                    if (nextAuthMethod) {
                      setValue("authenticationMethod", nextAuthMethod);
                    }
                  } else {
                    setValue("authenticationMethod", nextAuthMethod);
                    setValue("apiKey", "");
                  }
                  // Clear LiveKit fields when switching away from livekit
                  if (isLiveKitProvider(selectedProvider)) {
                    setValue("livekitUrl", "");
                    setValue("livekitApiKey", "");
                    setValue("livekitApiSecret", "");
                    setValue("livekitAgentName", "");
                    setValue("livekitConfigJson", {});
                    setValue("livekitMaxConcurrency", 5);
                  }
                  // "others" provider has no outbound path (user's own
                  // endpoint, nothing for us to call), so snap back to
                  // inbound if the user had outbound selected before.
                  if (value === "others") {
                    setValue("inbound", true, { shouldDirty: true });
                  }
                }
              }}
            />
            <ShowComponent
              condition={
                selectedProvider !== "others" &&
                !isLiveKitProvider(selectedProvider)
              }
            >
              <FormTextFieldV2
                control={control}
                fieldName="assistantId"
                placeholder="asst_xxx"
                required={
                  (!isSourceAgent && observabilityEnabled) || keysRequired
                }
                label="Assistant ID"
                fullWidth
                size="small"
                disabled={isPending}
                error={errors && !!errors.assistantId?.message}
                helperText={errors && errors.assistantId?.message}
                sx={{
                  "& .MuiInputLabel-root": {
                    fontWeight: 500,
                  },
                }}
                onChange={(e) => {
                  trigger("assistantId");
                  const value = e.target.value;
                  if (apiKey && value && hasProvider) {
                    debouncedMutate({
                      api_key: apiKey,
                      assistant_id: value,
                      provider: selectedProvider,
                      agent_id: agentDefinitionId,
                    });
                  }
                }}
              />
            </ShowComponent>
            <ShowComponent
              condition={
                selectedProvider !== "others" &&
                !isLiveKitProvider(selectedProvider)
              }
            >
              <FormSearchSelectFieldControl
                control={control}
                fieldName="authenticationMethod"
                label="Authentication Method"
                placeholder="Select authentication method"
                size="small"
                fullWidth
                sx={{
                  "& .MuiInputLabel-root": {
                    fontWeight: 500,
                  },
                }}
                options={AUTH_METHODS_BY_PROVIDER[selectedProvider] || []}
                required={!isSourceAgent && observabilityEnabled}
              />
            </ShowComponent>
            <ShowComponent
              condition={
                selectedProvider !== "others" &&
                !isLiveKitProvider(selectedProvider)
              }
            >
              <Stack direction={"column"} gap={0.75}>
                <Stack direction={"row"} alignItems={"center"} gap={2}>
                  <FormTextFieldV2
                    control={control}
                    fieldName="apiKey"
                    fieldType="password"
                    placeholder="Enter API key"
                    label="Provider API Key"
                    required={
                      (!isSourceAgent && observabilityEnabled) || keysRequired
                    }
                    error={errors && !!errors.apiKey?.message}
                    helperText={errors && errors.apiKey?.message}
                    fullWidth
                    size="small"
                    onChange={(e) => {
                      trigger("apiKey");
                      const value = e.target.value;
                      if (assistantId && value && hasProvider) {
                        debouncedMutate({
                          api_key: value,
                          assistant_id: assistantId,
                          provider: selectedProvider,
                          agent_id: agentDefinitionId,
                        });
                      }
                    }}
                  />
                  {/* A repo or upload agent has no provider, so nothing to sync with. */}
                  <ShowComponent condition={hasProvider}>
                    <Button
                      variant="outlined"
                      color="primary"
                      disabled={isPending}
                      sx={{
                        flexShrink: 0,
                      }}
                      startIcon={
                        <SvgColor
                          src="/assets/icons/ic_refresh.svg"
                          sx={{
                            animation: isPending
                              ? `${spin} 1s linear infinite`
                              : "none",
                          }}
                        />
                      }
                      onClick={handleSyncWithProvider}
                    >
                      Sync with provider
                    </Button>
                  </ShowComponent>
                </Stack>
                <ShowComponent condition={isPending}>
                  <Box
                    sx={{
                      display: "flex",
                      flexDirection: "row",
                      alignItems: "center",
                      gap: 1,
                      color: "status.info.fg",
                    }}
                  >
                    <SvgColor
                      src="/assets/icons/ic_refresh.svg"
                      sx={{
                        animation: `${spin} 1s linear infinite`,
                        width: "14px",
                        height: "14px",
                      }}
                    />
                    <Typography
                      typography={"s3"}
                      fontWeight={"fontWeightMedium"}
                    >
                      {`Syncing with ${selectedProvider}...`}
                    </Typography>
                  </Box>
                </ShowComponent>
                <ShowComponent condition={showSyncSuccess && !isPending}>
                  <Box
                    sx={{
                      display: "flex",
                      flexDirection: "row",
                      alignItems: "center",
                      gap: 0.5,
                      color: "status.success.fg",
                    }}
                  >
                    <SvgColor
                      src="/assets/icons/ic_success_fill.svg"
                      sx={{ width: 14, height: 14, color: "status.success.fg" }}
                    />
                    <Typography
                      typography={"s3"}
                      fontWeight={"fontWeightMedium"}
                    >
                      {`Synced with ${selectedProvider}`}
                    </Typography>
                  </Box>
                </ShowComponent>
              </Stack>
            </ShowComponent>
          </ShowComponent>
          {/* LiveKit-specific fields */}
          <ShowComponent condition={isLiveKitProvider(selectedProvider)}>
            <FormTextFieldV2
              control={control}
              fieldName="livekitUrl"
              placeholder="https://your-project.livekit.cloud"
              label="LiveKit Server URL"
              required={!isSourceAgent}
              fullWidth
              size="small"
              error={errors && !!errors.livekitUrl?.message}
              helperText={errors && errors.livekitUrl?.message}
            />
            <FormTextFieldV2
              control={control}
              fieldName="livekitApiKey"
              type="password"
              placeholder="APIxxxxxxxxxxxxxxxx"
              label="LiveKit API Key"
              required={!isSourceAgent}
              fullWidth
              size="small"
              autoComplete="new-password"
              error={errors && !!errors.livekitApiKey?.message}
              helperText={errors && errors.livekitApiKey?.message}
            />
            <FormTextFieldV2
              control={control}
              fieldName="livekitApiSecret"
              placeholder="Paste the secret you copied when creating the key"
              label="LiveKit API Secret"
              type="password"
              required={!isSourceAgent}
              fullWidth
              size="small"
              autoComplete="new-password"
              error={errors && !!errors.livekitApiSecret?.message}
              helperText={errors && errors.livekitApiSecret?.message}
            />
            <Stack direction="row" spacing={1} alignItems="center">
              <Box sx={{ flex: 1 }}>
                <FormTextFieldV2
                  control={control}
                  fieldName="livekitAgentName"
                  placeholder="e.g. test-agent"
                  label="Agent Name"
                  required={!isSourceAgent}
                  fullWidth
                  size="small"
                  error={errors && !!errors.livekitAgentName?.message}
                  helperText={errors && errors.livekitAgentName?.message}
                />
              </Box>
              <Button
                variant="outlined"
                size="small"
                onClick={validateLivekitCredentials}
                disabled={
                  livekitValidation === "validating" ||
                  !livekitUrl ||
                  !livekitApiKey ||
                  !livekitApiSecret ||
                  !livekitAgentName
                }
                sx={{
                  minWidth: 120,
                  whiteSpace: "nowrap",
                  borderColor:
                    livekitValidation === "valid"
                      ? "status.success.border"
                      : livekitValidation === "invalid"
                        ? "status.danger.border"
                        : "divider",
                  color:
                    livekitValidation === "valid"
                      ? "status.success.fg"
                      : livekitValidation === "invalid"
                        ? "status.danger.fg"
                        : "text.secondary",
                }}
              >
                {livekitValidation === "validating"
                  ? "Testing..."
                  : livekitValidation === "valid"
                    ? "Connected"
                    : livekitValidation === "invalid"
                      ? "Failed"
                      : "Test Connection"}
              </Button>
            </Stack>
            {livekitValidation === "invalid" && livekitValidationError && (
              <Typography
                typography="s3"
                color="status.danger.fg"
                sx={{ mt: -1 }}
              >
                {livekitValidationError}
              </Typography>
            )}
            <FormTextFieldV2
              control={control}
              fieldName="livekitConfigJson"
              placeholder='{"key": "value"}'
              label="Room Config JSON (Optional)"
              fullWidth
              size="small"
              multiline
              rows={6}
            />
          </ShowComponent>
          <ShowComponent condition={supportsConcurrency(selectedProvider)}>
            <FormTextFieldV2
              control={control}
              fieldName="livekitMaxConcurrency"
              label="Max Concurrent Sessions"
              placeholder="5"
              type="number"
              size="small"
              fullWidth
              {...concurrencyFieldProps(orgLimit)}
            />
          </ShowComponent>
          <ShowComponent
            condition={
              selectedProvider === "others" &&
              authenticationMethod === "basicAuth"
            }
          >
            <Stack direction={"row"} spacing={1.5}>
              <FormTextFieldV2
                control={control}
                fieldName="username"
                label="Username"
                placeholder="Add username"
                size="small"
                fullWidth
                required
              />
              <FormTextFieldV2
                control={control}
                fieldName="password"
                label="Password"
                placeholder="Add password"
                size="small"
                fullWidth
                required
              />
            </Stack>
          </ShowComponent>
          <ShowComponent
            condition={
              selectedProvider === "others" &&
              authenticationMethod === "bearerToken"
            }
          >
            <FormTextFieldV2
              control={control}
              fieldName="token"
              label="Token"
              required
              placeholder="Add token"
              size="small"
              fullWidth
            />
          </ShowComponent>

          {/* <ShowComponent
            condition={
              agentType === AGENT_TYPES.CHAT && authenticationMethod === "api_key"
            }
          >
            <AddHeadersSection control={control} />
          </ShowComponent> */}
          <FormSearchSelectFieldControl
            disabled={false}
            label="Select Knowledge Base"
            placeholder="Select"
            size="small"
            control={control}
            fieldName={`knowledgeBase`}
            fullWidth
            // createLabel="Create knowledge base"
            // handleCreateLabel={() => setOpenKnowledgeBase(true)}
            options={knowledgeBaseOptions}
            emptyMessage={"No knowledge base has been added"}
          />
          <Box>
            <FormTextFieldV2
              label="Prompt/Chains"
              required={!isSourceAgent}
              control={control}
              fieldName="description"
              placeholder="Describe the agent's purpose and functions"
              helperText={
                lastFetchedAt &&
                `Last synced with ${provider} ${formatDistanceToNow(lastFetchedAt)} ago`
              }
              multiline
              rows={3}
              size="small"
              fullWidth
              sx={{
                "& .MuiInputLabel-root": {
                  fontWeight: 500,
                },
              }}
            />
          </Box>
        </Box>
        {/* Call transport: decides whether a phone number is collected */}
        <ShowComponent condition={agentType === AGENT_TYPES.VOICE}>
          <Box
            display="flex"
            justifyContent="space-between"
            alignItems="center"
            gap={2}
            border={"1px solid"}
            borderColor={"background.neutral"}
            borderRadius={"8px !important"}
            bgcolor={"background.neutral"}
            p={1.5}
          >
            <Box display={"flex"} flexDirection={"column"}>
              <Typography
                typography="s1"
                fontWeight={"fontWeightMedium"}
                color={"text.primary"}
              >
                {VOICE_TRANSPORT_COPY[voiceTransport]?.title}
              </Typography>
              <Typography
                typography="s2_1"
                fontWeight={"fontWeightRegular"}
                color={"text.secondary"}
              >
                {VOICE_TRANSPORT_COPY[voiceTransport]?.description}
              </Typography>
            </Box>
            <ToggleButtonGroup
              value={voiceTransport}
              exclusive
              size="small"
              onChange={(_, value) => {
                if (!value) return;
                setValue("voiceTransport", value);
                if (value === VOICE_TRANSPORT.WEBRTC) {
                  clearErrors(["countryCode", "contactNumber"]);
                }
              }}
            >
              <ToggleButton value={VOICE_TRANSPORT.WEBRTC}>
                {VOICE_TRANSPORT_COPY[VOICE_TRANSPORT.WEBRTC].label}
              </ToggleButton>
              <ToggleButton value={VOICE_TRANSPORT.TELEPHONY}>
                {VOICE_TRANSPORT_COPY[VOICE_TRANSPORT.TELEPHONY].label}
              </ToggleButton>
            </ToggleButtonGroup>
          </Box>
        </ShowComponent>
        {/* Contact Number and Pin Code */}
        <ShowComponent
          condition={
            agentType === AGENT_TYPES.VOICE &&
            voiceTransport === VOICE_TRANSPORT.TELEPHONY
          }
        >
          <Box>
            <Grid container spacing={2} alignItems="flex-start">
              <Grid item>
                <FormSearchSelectFieldControl
                  control={control}
                  fieldName={"countryCode"}
                  label="Country Code"
                  required
                  size={"small"}
                  placeholder={"Select country code"}
                  sx={{
                    "& .MuiInputLabel-root": {
                      fontWeight: 500,
                    },
                  }}
                  options={pinCodeOptions.map((pinCodeOption) => {
                    return {
                      label:
                        `${pinCodeOption.label} (+${pinCodeOption.value})`
                          .length > 20
                          ? `${pinCodeOption.label.slice(0, 13)}... (+${pinCodeOption.value})`
                          : `${pinCodeOption.label} (+${pinCodeOption.value})`,
                      value: pinCodeOption.value,
                      component: (
                        <Box
                          sx={{
                            py: 1,
                            pr: 1,
                            display: "flex",
                            flexDirection: "row",
                            width: "100%",
                            alignItems: "center",
                            justifyContent: "space-between",
                          }}
                        >
                          <Box display="flex" alignItems="center" gap={1}>
                            <Image
                              src={pinCodeOption.countryFlag}
                              width="20px"
                              wrapperProps={{
                                style: {
                                  display: "flex",
                                  alignItems: "center",
                                },
                              }}
                            />
                            <Typography
                              variant="body2"
                              maxWidth={"100px"}
                              noWrap
                              textOverflow={"ellipsis"}
                            >
                              {pinCodeOption.label}
                            </Typography>
                          </Box>
                          <Typography
                            variant="body2"
                            fontWeight="fontWeightRegular"
                          >
                            +{pinCodeOption.value}
                          </Typography>
                        </Box>
                      ),
                    };
                  })}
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
                  sx={{
                    "& .MuiInputLabel-root": {
                      fontWeight: 500,
                    },
                  }}
                  onChange={() => trigger("contactNumber")}
                />
              </Grid>
            </Grid>
          </Box>
        </ShowComponent>

        {/* Language */}
        {/* Inbound Switch */}
        <ShowComponent condition={agentType === AGENT_TYPES.VOICE}>
          <Stack spacing={1}>
            <Box
              display="flex"
              justifyContent="space-between"
              alignItems="center"
              border={"1px solid"}
              borderColor={"background.neutral"}
              borderRadius={"8px !important"}
              p={1.5}
              zIndex={999}
            >
              <Box display={"flex"} flexDirection={"column"}>
                <Typography
                  typography="s1"
                  fontWeight={"fontWeightMedium"}
                  color={"text.primary"}
                >
                  {inbound
                    ? INBOUND_OUTBOUND_COPY.inbound.title
                    : INBOUND_OUTBOUND_COPY.outbound.title}
                </Typography>
                <Typography
                  typography="s2_1"
                  fontWeight={"fontWeightRegular"}
                  color={"text.primary"}
                >
                  {inbound
                    ? INBOUND_OUTBOUND_COPY.inbound.description
                    : INBOUND_OUTBOUND_COPY.outbound.description}
                </Typography>
              </Box>
              <CustomTooltip
                show={true}
                title={
                  outboundLocked
                    ? "Outbound calls aren't supported for the Others provider. The agent uses your own endpoint, so only inbound is available."
                    : inbound
                      ? INBOUND_OUTBOUND_COPY.inbound.tooltip
                      : INBOUND_OUTBOUND_COPY.outbound.tooltip
                }
                placement="bottom"
                arrow
                size="small"
                type="black"
              >
                <Box>
                  <SwitchField
                    control={control}
                    fieldName="inbound"
                    label=""
                    onChange={() => trigger(["apiKey", "assistantId"])}
                    labelPlacement="end"
                    disabled={outboundLocked}
                  />
                </Box>
              </CustomTooltip>
            </Box>
            {outboundLocked && (
              <Typography
                typography="s2_1"
                fontWeight="fontWeightRegular"
                color="text.secondary"
              >
                Outbound is not supported for the Others provider. This agent
                uses your own endpoint, which we can only receive calls into.
              </Typography>
            )}

            <Box
              display="flex"
              justifyContent="space-between"
              alignItems="center"
              border={"1px solid"}
              borderColor={"background.neutral"}
              borderRadius={"8px !important"}
              p={1.5}
            >
              <Box display={"flex"} flexDirection={"column"}>
                <Typography
                  typography="s1"
                  fontWeight={"fontWeightMedium"}
                  color={"text.primary"}
                >
                  {TARGET_SPEAKS_FIRST_COPY.title}
                </Typography>
                <Typography
                  typography="s2_1"
                  fontWeight={"fontWeightRegular"}
                  color={"text.secondary"}
                >
                  {TARGET_SPEAKS_FIRST_COPY.description}
                </Typography>
              </Box>
              <CustomTooltip
                show={true}
                title={TARGET_SPEAKS_FIRST_COPY.tooltip}
                placement="bottom"
                arrow
                size="small"
                type="black"
              >
                <Box>
                  <SwitchField
                    control={control}
                    fieldName="targetSpeaksFirst"
                    label=""
                    labelPlacement="end"
                  />
                </Box>
              </CustomTooltip>
            </Box>
          </Stack>
        </ShowComponent>
        <ShowComponent
          condition={
            isSourceAgent ||
            (agentType === AGENT_TYPES.VOICE &&
              selectedProvider !== "others" &&
              !isLiveKitProvider(selectedProvider))
          }
        >
          <Stack>
            <CustomTooltip
              title={
                voiceProviderImportUnavailable
                  ? isCapabilitiesError
                    ? "Unable to verify whether provider-import observability is enabled on this deployment"
                    : "Provider-import observability is unavailable on this deployment"
                  : "You need to add api key and assistant id to enable observability"
              }
              show={!canEnableObservability}
              size="small"
              arrow
              type={undefined}
            >
              <span
                style={{
                  width: "fit-content",
                }}
              >
                <FormCheckboxField
                  control={control}
                  fieldName="observabilityEnabled"
                  label={
                    voiceProviderImportUnavailable
                      ? "Enable Observability (Unavailable on this deployment)"
                      : "Enable Observability"
                  }
                  labelPlacement="end"
                  helperText={""}
                  defaultValue={true}
                  onChange={() => {
                    if (!isSourceAgent && voiceProviderImportEnabled) {
                      trigger(["apiKey", "assistantId"]);
                    }
                  }}
                  disabled={!canEnableObservability}
                />
              </span>
            </CustomTooltip>
            <Typography
              typography="s2"
              color="text.secondary"
              sx={{ marginLeft: 1 }}
              fontWeight="500"
            >
              {voiceProviderImportUnavailable
                ? isCapabilitiesError
                  ? "Unable to verify whether provider-import observability is enabled on this deployment."
                  : "Provider-import observability is unavailable on this deployment. Enable COLLECTOR_SERVICE_GRANTS_ENABLED=true in the backend environment to pull calls into Observe, or instrument your voice app directly with traceAI."
                : "Enable if you want to monitor this agent"}
            </Typography>
            {!isSourceAgent && (
              <ProviderConnectionHealth agentDefinitionId={agentDefinitionId} />
            )}
          </Stack>
        </ShowComponent>
      </Box>
      {/* we are temporarily not allowing user to create  Knowledge Base from here due to some cases we will comeback with a solution soon  */}

      {/* <CreateKnowledgeBaseDrawer
        open={openKnowledgeBase}
        onClose={() => setOpenKnowledgeBase(false)}
        setHasData={null}
        refreshGrid={(id) => {
          queryClient.invalidateQueries(["knowledge-base"]);
          setValue("knowledgeBase", id, { shouldDirty: true });
        }}
      /> */}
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
