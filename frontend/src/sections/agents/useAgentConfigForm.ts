import { useEffect, useReducer, useRef } from "react";
import { useForm, type UseFormReturn } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import type { EnqueueSnackbar } from "notistack";
import type { AxiosResponse } from "axios";
import type { AgentVersionCreateResponseApi } from "src/generated/api-contracts/api.schemas";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useCreateAgentDefinitionVersion } from "src/api/agent-definition/agent-definition-version";
import { getApiErrorData } from "src/utils/apiError";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { getAgentFormValues, type AgentVersionDetails } from "./common";
import { agentDefinitionEventFields } from "./agentDefinitionEventFields";
import {
  buildAgentDefinitionPayload,
  NEW_VERSION,
} from "./agentDefinitionPayload";
import type {
  AgentDefinitionSchema,
  AgentFormOutput,
  AgentFormValues,
} from "./agentDefinitionSchema";

type AgentForm = UseFormReturn<AgentFormValues, unknown, AgentFormOutput>;

export const useAgentConfigForm = (
  schema: AgentDefinitionSchema,
  agentDetails?: AgentVersionDetails | null,
) => {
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
    subscribe,
  }: AgentForm = useForm<AgentFormValues, unknown, AgentFormOutput>({
    mode: "onSubmit",
    resolver: zodResolver(schema, undefined, { mode: "async" }),
    defaultValues: getAgentFormValues(agentDetails),
  });

  // Followed through a subscription: reading formState.isDirty here would
  // render the whole form when the first character is typed.
  const edited = useRef(false);
  const [timesCleared, countCleared] = useReducer((n: number) => n + 1, 0);
  useEffect(
    () =>
      subscribe({
        formState: { isDirty: true },
        callback: ({ isDirty = false }) => {
          if (edited.current && !isDirty) countCleared();
          edited.current = isDirty;
        },
      }),
    [subscribe],
  );

  // The details are read again on focus. A change to the version being edited
  // waits until its edits are saved or cancelled, so it never replaces them;
  // another version loads its own values at once.
  const loaded = useRef(agentDetails);
  useEffect(() => {
    if (!agentDetails?.configuration_snapshot) return;
    if (loaded.current === agentDetails) return;
    if (edited.current && loaded.current?.id === agentDetails.id) return;
    loaded.current = agentDetails;
    reset(getAgentFormValues(agentDetails));
  }, [agentDetails, timesCleared, reset]);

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
    hasEdits: () => edited.current,
  };
};

// Where a refusal's detail keys land on the form.
const REFUSAL_FIELDS = {
  api_key: "apiKey",
  assistant_id: "assistantId",
  instrumentation: "observabilityEnabled",
  observability_enabled: "observabilityEnabled",
} as const;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null;

const firstMessage = (details: unknown, key: string): string => {
  const messages = isRecord(details) ? details[key] : undefined;
  const first: unknown = Array.isArray(messages) ? messages[0] : undefined;
  return typeof first === "string" ? first : "";
};

const saveErrorMessage = (saveError: unknown): string => {
  const refusal = getApiErrorData(saveError);
  const reason =
    (typeof refusal.error === "string" && refusal.error) ||
    firstMessage(refusal.details, "non_field_errors");
  return getInlineActionErrorMessage(
    { ...refusal, result: reason },
    "Failed to update agent definition. Please try again.",
    { allowPermissionDenied: true },
  );
};

type SaveResponse = AxiosResponse<AgentVersionCreateResponseApi>;

interface AgentSubmitOptions {
  agentDefinitionId?: string;
  agentKind?: string | null;
  reset: AgentForm["reset"];
  enqueueSnackbar: EnqueueSnackbar;
  setFieldError?: AgentForm["setError"];
  setValue?: AgentForm["setValue"];
  setSelectedVersion?: (versionId: string) => void;
  onClose?: (response: SaveResponse) => void;
}

export const useAgentSubmit = ({
  agentDefinitionId,
  agentKind,
  reset,
  enqueueSnackbar,
  setFieldError = () => {},
  setValue = () => {},
  setSelectedVersion,
  onClose,
}: AgentSubmitOptions) => {
  const isSourceAgent = agentKind === "source";
  const {
    mutateAsync,
    error: saveError,
    reset: clearError,
  } = useCreateAgentDefinitionVersion({
    agentDefinitionId,
    errorHandled: true,
    // Runs even when the form is gone, for example after a switch to another tab.
    onSuccess: (response: SaveResponse) => {
      enqueueSnackbar(
        response.data?.message || "Version updated successfully!",
        { variant: "success" },
      );
      const savedVersion = response.data?.version?.id;
      if (savedVersion) setSelectedVersion?.(savedVersion);
    },
  });

  // Resolves to whether the version was saved.
  const onSubmit = async (data: AgentFormOutput) => {
    let shownOnForm = false;
    try {
      const payload = buildAgentDefinitionPayload(data, {
        rules: NEW_VERSION,
        isSourceAgent,
      });

      trackEvent(Events.updateAgentDefClicked, {
        [PropertyName.id]: agentDefinitionId,
        [PropertyName.source]: "agent_def",
        [PropertyName.formFields]: agentDefinitionEventFields(payload),
      });

      await mutateAsync(payload, {
        onSuccess: (response: SaveResponse) => {
          // Never keep a typed public key in the form after it is saved.
          reset({
            ...data,
            vapiPublicKey: "",
            removeVapiPublicKey: false,
            hasVapiPublicKey: data.removeVapiPublicKey
              ? false
              : Boolean(data.hasVapiPublicKey || data.vapiPublicKey?.trim()),
          });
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
        isRecord(refusal.details)
      ) {
        Object.entries(REFUSAL_FIELDS).forEach(([key, field]) => {
          const message = firstMessage(refusal.details, key);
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
