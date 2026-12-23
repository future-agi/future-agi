import { useEffect, useRef } from "react";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useCreateAgentDefinitionVersion } from "src/api/agent-definition/agent-definition-version";
import { getApiErrorData } from "src/utils/apiError";
import { getAgentFormValues } from "./common";
import { agentDefinitionEventFields } from "./agentDefinitionEventFields";
import logger from "src/utils/logger";
import {
  AGENT_TYPES,
  isLiveKitProvider,
  supportsConcurrency,
  VOICE_TRANSPORT,
} from "./constants";

export const useAgentConfigForm = (schema, agentDetails) => {
  const {
    control,
    handleSubmit,
    reset,
    watch,
    formState,
    setError,
    setValue,
    getValues,
    trigger,
    clearErrors,
  } = useForm({
    mode: "onSubmit",
    resolver: zodResolver(schema, undefined, { mode: "async" }),
    defaultValues: getAgentFormValues(agentDetails),
  });
  const { isDirty } = formState;

  // The details are read again on focus. A change to the version being edited
  // waits until its edits are saved or cancelled, so it never replaces them;
  // another version loads its own values at once.
  const loaded = useRef(agentDetails);
  useEffect(() => {
    if (!agentDetails?.configuration_snapshot) return;
    if (loaded.current === agentDetails) return;
    if (isDirty && loaded.current?.id === agentDetails.id) return;
    loaded.current = agentDetails;
    reset(getAgentFormValues(agentDetails));
  }, [agentDetails, isDirty, reset]);

  return {
    control,
    handleSubmit,
    reset,
    watch,
    formState,
    setError,
    setValue,
    getValues,
    trigger,
    clearErrors,
  };
};

// Where a refusal's detail keys land on the form.
const REFUSAL_FIELDS = {
  api_key: "apiKey",
  assistant_id: "assistantId",
  instrumentation: "observabilityEnabled",
  observability_enabled: "observabilityEnabled",
};

const saveErrorMessage = (saveError) => {
  const { error, details } = getApiErrorData(saveError);
  return (
    (typeof error === "string" && error) ||
    details?.non_field_errors?.[0] ||
    "Failed to update agent definition. Please try again."
  );
};

export const useAgentSubmit = ({
  agentDefinitionId,
  agentKind,
  reset,
  enqueueSnackbar,
  setFieldError = () => {},
  setValue = () => {},
  setSelectedVersion,
  onClose,
}) => {
  const isSourceAgent = agentKind === "source";
  const {
    mutateAsync,
    error: saveError,
    reset: clearError,
  } = useCreateAgentDefinitionVersion({
    agentDefinitionId,
    errorHandled: true,
    onSuccess: (response) =>
      enqueueSnackbar(
        response.data?.message || "Version updated successfully!",
        { variant: "success" },
      ),
  });

  // Resolves to whether the version was saved.
  const onSubmit = async (data) => {
    let shownOnForm = false;
    try {
      // Build payload with snake_case keys for the backend
      let payload = {
        agent_type: data.agentType,
        agent_name: data.agentName,
        languages: data.languages,
        provider: data.provider,
        api_key: data.apiKey,
        assistant_id: data.assistantId,
        description: data.description,
        knowledge_base: data.knowledgeBase || null,
        contact_number: data.contactNumber,
        inbound: data.inbound,
        target_speaks_first: data.targetSpeaksFirst,
        commit_message: data.commitMessage,
        observability_enabled: data.observabilityEnabled,
        authentication_method: "api_key",
        model: data.model,
        model_details: data.modelDetails,
        username: data.username,
        password: data.password,
        token: data.token,
        headers: data.headers,
        livekit_url: data.livekitUrl,
        livekit_api_key: data.livekitApiKey,
        livekit_api_secret: data.livekitApiSecret,
        livekit_agent_name: data.livekitAgentName,
        livekit_config_json: data.livekitConfigJson,
        livekit_max_concurrency: data.livekitMaxConcurrency,
        // Blank is dropped below and keeps the saved key; null removes it.
        vapi_public_key: data.removeVapiPublicKey
          ? null
          : (data.vapiPublicKey ?? "").trim(),
      };

      // Only process and include voice-specific fields for voice agents
      let voiceContactNumber = null;
      if (data.agentType === "voice") {
        const fullContactNumber = data?.countryCode
          ? `+${data.countryCode}${data.contactNumber.trim()}`
          : data.contactNumber.trim();
        // A web (WebRTC) simulation carries no number — the backend reads an
        // empty contact_number as the signal to run over WebRTC.
        payload.contact_number =
          data.voiceTransport === VOICE_TRANSPORT.TELEPHONY
            ? fullContactNumber
            : "";
        delete payload.model;
        delete payload.model_details;

        // Parse LiveKit fields for backend. LiveKit supports both web (WebRTC,
        // no number) and telephony (SIP, with number); contact_number is set
        // above from the transport toggle, so don't force it empty here.
        if (isLiveKitProvider(data.provider)) {
          if (
            !payload.livekit_config_json ||
            (typeof payload.livekit_config_json === "string" &&
              !payload.livekit_config_json.trim())
          ) {
            payload.livekit_config_json = {};
          } else if (typeof payload.livekit_config_json === "string") {
            try {
              payload.livekit_config_json = JSON.parse(
                payload.livekit_config_json,
              );
            } catch (e) {
              logger.error("Failed to parse livekit_config_json", e);
              payload.livekit_config_json = {};
            }
          }
        }

        // Concurrency applies to every web provider (livekit / vapi / retell),
        // so send it whenever the provider supports concurrent cases.
        if (supportsConcurrency(data.provider)) {
          payload.livekit_max_concurrency =
            parseInt(data.livekitMaxConcurrency, 10) || 5;
        }

        // Remove LiveKit-only fields for non-LiveKit providers, keeping the
        // shared concurrency value for vapi/retell.
        if (!isLiveKitProvider(data.provider)) {
          delete payload.livekit_url;
          delete payload.livekit_api_key;
          delete payload.livekit_api_secret;
          delete payload.livekit_agent_name;
          delete payload.livekit_config_json;
          if (!supportsConcurrency(data.provider)) {
            delete payload.livekit_max_concurrency;
          }
        }

        // Only a Vapi assistant has a public key.
        if (data.provider !== "vapi") {
          delete payload.vapi_public_key;
        }

        voiceContactNumber = payload.contact_number;
      } else {
        // Remove voice-specific fields for non-voice agents
        delete payload.country_code;
        payload["contact_number"] = ""; //dummy number
        delete payload.provider;
        delete payload.api_key;
        delete payload.assistant_id;
        if (!isSourceAgent) delete payload.observability_enabled;
        delete payload.authentication_method;
        delete payload.livekit_url;
        delete payload.livekit_api_key;
        delete payload.livekit_api_secret;
        delete payload.livekit_agent_name;
        delete payload.livekit_config_json;
        delete payload.livekit_max_concurrency;
        delete payload.vapi_public_key;
      }

      if (payload?.authentication_method !== "api_key") {
        delete payload.api_key;
        delete payload.assistant_id;
        if (!isSourceAgent) delete payload.observability_enabled;
      }

      //remove empty headers
      payload.headers = payload.headers?.filter(
        (header) => header?.key?.trim() !== "" && header?.value?.trim() !== "",
      );

      if (
        (payload?.authentication_method === "api_key" &&
          payload.agent_type !== AGENT_TYPES.CHAT) ||
        payload?.headers?.length === 0
      ) {
        delete payload.headers;
      }

      if (payload?.authentication_method !== "basicAuth") {
        delete payload.username;
        delete payload.password;
      }
      if (payload?.authentication_method !== "bearerToken") {
        delete payload.token;
      }
      if (payload?.authentication_method === "noAuth") {
        delete payload.api_key;
        delete payload.assistant_id;
        delete payload.username;
        delete payload.password;
        delete payload.token;
      }

      payload = Object.fromEntries(
        Object.entries(payload).filter(([, value]) => value !== ""),
      );

      // contact_number has to survive that strip. An empty string is what tells
      // the backend to run over WebRTC, and the version endpoint only writes
      // fields present in the request — omitting it keeps the previous number.
      if (voiceContactNumber !== null) {
        payload.contact_number = voiceContactNumber;
      }

      // A code agent's description may be empty on purpose; omitting it makes
      // the version endpoint keep the definition's placeholder text instead.
      if (isSourceAgent) {
        payload.description = data.description ?? "";
      }

      trackEvent(Events.updateAgentDefClicked, {
        [PropertyName.id]: agentDefinitionId,
        [PropertyName.source]: "agent_def",
        [PropertyName.formFields]: agentDefinitionEventFields(payload),
      });

      await mutateAsync(payload, {
        onSuccess: (response) => {
          // Never keep a typed public key in the form after it is saved.
          reset({
            ...data,
            vapiPublicKey: "",
            removeVapiPublicKey: false,
            hasVapiPublicKey: data.removeVapiPublicKey
              ? false
              : Boolean(data.hasVapiPublicKey || data.vapiPublicKey?.trim()),
          });
          const savedVersion = response.data?.version?.id;
          if (savedVersion) setSelectedVersion?.(savedVersion);
          onClose?.(response);
        },
        onError: () => {
          shownOnForm = true;
        },
      });
      return true;
    } catch (err) {
      if (!shownOnForm) {
        enqueueSnackbar(saveErrorMessage(err), { variant: "error" });
        return false;
      }
      const refusal = getApiErrorData(err);
      // Only this code names form fields; an ordinary 400 also carries details.
      if (
        refusal.code === "observability_prerequisite_missing" &&
        refusal.details &&
        typeof refusal.details === "object"
      ) {
        Object.entries(REFUSAL_FIELDS).forEach(([key, field]) => {
          const message = refusal.details[key]?.[0];
          if (message) setFieldError(field, { type: "server", message });
        });
        setValue("observabilityEnabled", false);
      }
      return false;
    }
  };

  return {
    onSubmit,
    error: saveError ? saveErrorMessage(saveError) : "",
    clearError,
  };
};
