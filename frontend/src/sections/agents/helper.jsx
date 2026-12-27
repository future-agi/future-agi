import React from "react";
import SvgColor from "src/components/svg-color";
import { z } from "zod";
import CallLogsCellRenderer from "./CallLogs/CallLogsCellRenderer";
import withVoiceQuickFilter from "./CallLogs/withVoiceQuickFilter";
import VoiceCostCell from "./CallLogs/VoiceCostCell";
import VoiceLatencyCell from "./CallLogs/VoiceLatencyCell";
import VoiceTokenCell from "./CallLogs/VoiceTokenCell";
import TalkRatioCell from "./CallLogs/TalkRatioCell";
import EvalCellRenderer from "../test-detail/CellRenderers/EvalCellRenderer";
import CallLogsHeaderCellRenderer from "./CallLogs/CallLogsHeaderCellRenderer";
import { useQuery } from "@tanstack/react-query";
import axios, { readQuery, endpoints } from "src/utils/axios";
import { Box, Skeleton } from "@mui/material";
import EvaluationCell from "src/sections/projects/LLMTracing/Renderers/EvaluationCell";
import { evalColumnMinWidth } from "src/sections/projects/LLMTracing/evalCellModel";
import {
  AGENT_TYPES,
  connectPromptError,
  isLiveKitProvider,
  VOICE_TRANSPORT,
} from "./constants";
import AnnotationHeaderCellRenderer from "./CallLogs/AnnotationHeaderCellRenderer";
import NewAnnotationCellRenderer from "./NewAnnotationCellRenderer";
import {
  isListCursorContinuationLimitError,
  listContinuationParams,
  loadExactListPage,
} from "src/sections/projects/LLMTracing/listCursorPagination";
import { getVoiceCallFilterField } from "src/sections/projects/LLMTracing/voiceCallFilterFields";

const voiceColumnLabel = (responseKey) => {
  const field = getVoiceCallFilterField(responseKey);
  return field?.columnLabel || field?.label || responseKey;
};

export const agentDefinitionSections = [
  {
    id: "basic-info",
    title: "Basic Info",
  },
  {
    id: "configuration ",
    title: "Configuration",
  },
  {
    id: "behavior-config",
    title: "Behaviour",
  },
];

export const stepFields = [
  ["agentType", "agentName", "languages"],
  [
    "provider",
    "assistantId",
    "apiEndpoint",
    "authenticationMethod",
    "apiKey",
    "countryCode",
    "contactNumber",
    "observabilityEnabled",
    "model",
  ],
  [
    "description",
    "knowledgeBase",
    "inbound",
    "targetSpeaksFirst",
    "commitMessage",
  ],
];

export const emptyAgentSteps = [
  {
    id: "agent-definition",
    title: "Agent Definition",
    subtitle:
      "Set up and manage AI agent configuration for testing and communication",
    icon: "/assets/icons/navbar/ic_project.svg",
  },
  {
    id: "agent-scenarios",
    title: "Agent Scenarios",
    subtitle: "Create and customize test scenarios for your AI agents",
    icon: "/assets/icons/navbar/ic_sessions.svg",
  },
  {
    id: "tests-and-observability",
    title: "Tests and Observability",
    subtitle: "Monitor, test, and analyze your AI agent's performance",
    icon: "/assets/icons/navbar/ic_run.svg",
  },
];

// New schema including all fields in the accordions
export const createAgentDefinitionSchema = (options) => {
  const keysRequired = options?.keysRequired || false;
  const agentDefinitionId = options?.agentDefinitionId;
  const isSourceAgent = options?.agentKind === "source";
  return z
    .object({
      // Basic Information
      agentType: z.string().min(1, "Agent type is required"),
      agentName: z.string().trim().min(1, "Agent name is required"),
      languages: z
        .array(z.string())
        .min(1, "At least one language is required"),

      // Configuration
      provider: z.string().optional(),
      // Required-ness lives in the superRefine below, which can see the provider.
      assistantId: z.string().optional(),
      // apiEndpoint: z.string().optional(),
      authenticationMethod: z.string().optional(),
      apiKey: z.string().optional(),
      // Write-only Vapi public key: blank keeps the saved key, removing sends null.
      vapiPublicKey: z.string().optional(),
      removeVapiPublicKey: z.boolean().optional(),
      hasVapiPublicKey: z.boolean().optional(),
      observabilityEnabled: z.boolean().default(false),
      username: z.string().optional(),
      password: z.string().optional(),
      token: z.string().optional(),
      headers: z
        .array(
          z.object({
            key: z.string(),
            value: z.string(),
          }),
        )
        .optional(),

      // Behaviour
      // A code agent keeps its instructions in its stored Agent, so its description can be empty.
      description: isSourceAgent
        ? z.string().trim()
        : z.string().trim().min(1, "Description is required"),
      knowledgeBase: z.string().optional(),
      countryCode: z.string().optional(),
      contactNumber: z.string().optional(),
      // Form-only: chooses how the test call reaches the agent. Never sent to
      // the backend, which derives the mode from contact_number.
      voiceTransport: z
        .enum([VOICE_TRANSPORT.WEBRTC, VOICE_TRANSPORT.TELEPHONY])
        .default(VOICE_TRANSPORT.WEBRTC),
      inbound: z.boolean(),
      targetSpeaksFirst: z.boolean().optional().default(false),
      commitMessage: z.string().min(1, "Commit message is required"),
      model: z.string().optional(),
      modelDetails: z.any().optional().nullable(),

      // LiveKit fields
      livekitUrl: z.string().optional(),
      livekitApiKey: z.string().optional(),
      livekitApiSecret: z.string().optional(),
      livekitAgentName: z.string().optional(),
      livekitConfigJson: z.any().optional().nullable(),
      // NOTE: max is not enforced here — the backend caps via
      // DEFAULT_ORG_LIMIT exposed on /accounts/user-info/. The UI reads the
      // value from `useAuthContext().orgLimit` and sets `inputProps.max` on
      // the TextField. The server-side IntegerField validator is the
      // authoritative cap; zod only guards the lower bound.
      livekitMaxConcurrency: z.coerce
        .number()
        .min(1, "Must be at least 1")
        .optional()
        .nullable(),
    })
    .superRefine(async (data, ctx) => {
      // LiveKit authenticates with livekit_api_key/secret and has no Assistant
      // ID, so it is exempt from the provider-key requirement.
      if (keysRequired && !isLiveKitProvider(data.provider)) {
        if (!data.assistantId) {
          ctx.addIssue({
            path: ["assistantId"],
            message: "Assistant ID is required",
            code: z.ZodIssueCode.custom,
          });
        }
        if (!data.apiKey) {
          ctx.addIssue({
            path: ["apiKey"],
            message: "API key is required",
            code: z.ZodIssueCode.custom,
          });
        }
      }

      // The transport toggle decides whether a phone number is collected at
      // all. In webrtc mode the number is cleared on submit, so anything left
      // in the field is ignored rather than validated.
      if (
        data.agentType === AGENT_TYPES.VOICE &&
        !isLiveKitProvider(data.provider) &&
        data.voiceTransport === VOICE_TRANSPORT.TELEPHONY
      ) {
        const hasCountryCode = !!data.countryCode?.trim();
        const hasContactNumber = !!data.contactNumber?.trim();
        if (!hasCountryCode) {
          ctx.addIssue({
            path: ["countryCode"],
            message: "Country code is required for a phone simulation",
            code: z.ZodIssueCode.custom,
          });
        }
        if (!hasContactNumber) {
          ctx.addIssue({
            path: ["contactNumber"],
            message: "Contact number is required for a phone simulation",
            code: z.ZodIssueCode.custom,
          });
        }
        if (hasContactNumber) {
          const trimmedNumber = data.contactNumber.trim();
          if (!/^\d+$/.test(trimmedNumber)) {
            ctx.addIssue({
              path: ["contactNumber"],
              message: "Contact number must contain only digits",
              code: z.ZodIssueCode.custom,
            });
          } else if (trimmedNumber.length < 10) {
            ctx.addIssue({
              path: ["contactNumber"],
              message: "Contact number must be at least 10 digits",
              code: z.ZodIssueCode.custom,
            });
          } else if (trimmedNumber.length > 12) {
            ctx.addIssue({
              path: ["contactNumber"],
              message: "Contact number cannot exceed 12 digits",
              code: z.ZodIssueCode.custom,
            });
          }
        }
      }

      // A new LiveKit or phone agent's prompt is never read from the agent
      // itself: its builds are written from this one. An empty one is refused
      // above. An "others" agent is a phone agent only when it is reached by
      // its number, with no assistant ID, as the server reads it. Saving an
      // existing agent (one with an id) is checked as before.
      const phoneTarget =
        data.provider === "others" &&
        data.voiceTransport === VOICE_TRANSPORT.TELEPHONY &&
        !!data.contactNumber?.trim() &&
        !data.assistantId?.trim();
      const promptError =
        !agentDefinitionId &&
        !isSourceAgent &&
        data.agentType === AGENT_TYPES.VOICE &&
        (isLiveKitProvider(data.provider) || phoneTarget) &&
        data.description
          ? connectPromptError(data.description)
          : null;
      if (promptError) {
        ctx.addIssue({
          path: ["description"],
          message: promptError,
          code: z.ZodIssueCode.custom,
        });
      }

      if (isLiveKitProvider(data.provider)) {
        // A code agent only carries the word livekit; its credentials are not on this form.
        if (!isSourceAgent) {
          if (!data.livekitUrl || data.livekitUrl.trim() === "") {
            ctx.addIssue({
              path: ["livekitUrl"],
              message: "LiveKit Server URL is required",
              code: z.ZodIssueCode.custom,
            });
          }
          if (!data.livekitApiKey || data.livekitApiKey.trim() === "") {
            ctx.addIssue({
              path: ["livekitApiKey"],
              message: "LiveKit API Key is required",
              code: z.ZodIssueCode.custom,
            });
          }
          if (!data.livekitApiSecret || data.livekitApiSecret.trim() === "") {
            ctx.addIssue({
              path: ["livekitApiSecret"],
              message: "LiveKit API Secret is required",
              code: z.ZodIssueCode.custom,
            });
          }
          if (!data.livekitAgentName || data.livekitAgentName.trim() === "") {
            ctx.addIssue({
              path: ["livekitAgentName"],
              message: "Agent Name is required",
              code: z.ZodIssueCode.custom,
            });
          }
        }
      } else if (data.provider === "others") {
        // if (data.authenticationMethod === "api_key") {
        //   if (!data.username || data.username.trim() === "") {
        //     ctx.addIssue({
        //       path: ["username"],
        //       message: "Username is required",
        //       code: z.ZodIssueCode.custom,
        //     });
        //   }
        //   if (!data.password || data.password.trim() === "") {
        //     ctx.addIssue({
        //       path: ["password"],
        //       message: "Password is required",
        //       code: z.ZodIssueCode.custom,
        //     });
        //   }
        // } else if (data.authenticationMethod === "bearer_token") {
        //   if (!data.token || data.token.trim() === "") {
        //     ctx.addIssue({
        //       path: ["token"],
        //       message: "Token is required",
        //       code: z.ZodIssueCode.custom,
        //     });
        //   }
        // }
      } else {
        if (
          data.agentType === AGENT_TYPES.VOICE &&
          ((!isSourceAgent && data.observabilityEnabled) ||
            keysRequired ||
            !data.inbound)
        ) {
          if (!data?.authenticationMethod) {
            ctx.addIssue({
              path: ["authenticationMethod"],
              message: "Authentication method is required",
              code: z.ZodIssueCode.custom,
            });
          }
          if (!data.provider || data.provider.trim() === "") {
            ctx.addIssue({
              path: ["provider"],
              message: "Please select a provider",
              code: z.ZodIssueCode.custom,
            });
          }
          if (!data.apiKey) {
            ctx.addIssue({
              path: ["apiKey"],
              message: "API key is required",
              code: z.ZodIssueCode.custom,
            });
          } else {
            if (!data.provider) {
              ctx.addIssue({
                path: ["provider"],
                message: "Please select a provider",
                code: z.ZodIssueCode.custom,
              });
            }
            try {
              await axios.post(endpoints.agentDefinitions.verifyApiKey, {
                provider: data.provider,
                api_key: data.apiKey,
                ...(agentDefinitionId && { agent_id: agentDefinitionId }),
              });
            } catch (error) {
              ctx.addIssue({
                path: ["apiKey"],
                message: "Invalid API key",
                code: z.ZodIssueCode.custom,
              });
            }
          }
          if (!data.assistantId) {
            ctx.addIssue({
              path: ["assistantId"],
              message: "Assistant ID is required",
              code: z.ZodIssueCode.custom,
            });
          } else {
            if (!data.provider) {
              ctx.addIssue({
                path: ["provider"],
                message: "Please select a provider",
                code: z.ZodIssueCode.custom,
              });
            } else if (!data.apiKey) {
              ctx.addIssue({
                path: ["apiKey"],
                message: "Please enter a valid API key",
                code: z.ZodIssueCode.custom,
              });
            } else {
              try {
                await axios.post(endpoints.agentDefinitions.verifyAssistantId, {
                  provider: data.provider,
                  api_key: data.apiKey,
                  assistant_id: data.assistantId,
                  ...(agentDefinitionId && { agent_id: agentDefinitionId }),
                });
              } catch (error) {
                ctx.addIssue({
                  path: ["assistantId"],
                  message: "Invalid assistant ID",
                  code: z.ZodIssueCode.custom,
                });
              }
            }
          }
        }
      }
    });
};

export const defaultAgentDefinitionValues = {
  agentType: "",
  agentName: "",
  provider: "",
  apiKey: "",
  vapiPublicKey: "",
  removeVapiPublicKey: false,
  hasVapiPublicKey: false,
  assistantId: "",
  description: "",
  languages: ["en"],
  knowledgeBase: "",
  countryCode: "",
  contactNumber: "",
  inbound: true,
  targetSpeaksFirst: false,
  commitMessage: "",
  observabilityEnabled: false,
  token: "",
  authenticationMethod: "",
  username: "",
  password: "",
  livekitUrl: "",
  livekitApiKey: "",
  livekitApiSecret: "",
  livekitAgentName: "",
  livekitConfigJson: "",
  livekitMaxConcurrency: 5,
  _livekitCredentialsValid: false,
  // Future AGI Cloud skipped the check: not verified, but the step may go on.
  _livekitCredentialsSkipped: false,
};

export const icon = (name) => (
  <SvgColor
    src={`/assets/icons/agent/${name}.svg`}
    sx={{ width: 14, height: 14 }}
  />
);

export const generateEvalColumnsFromConfig = (items = []) => {
  if (!items.length) return [];

  // Return flat columns (not grouped). AG Grid column groups in this
  // project were being silently dropped — flattening sidesteps that and
  // matches how the `list_spans_observe` trace list renders eval columns.
  return items.map((item) => {
    const evalId = item.id;
    const displayName = item.name?.replace(/_/g, " ") || evalId;
    const isReason = item.source_field === "reason";
    const dataKey = isReason ? item.parent_eval_id : evalId;

    // CHOICES evals render one column per choice (id `${configId}**${choice}`)
    // carrying the per-choice percentage as a FLAT row key — the same contract
    // list_traces_of_session uses. Nested `eval_outputs` is keyed by config id
    // and never matches a per-choice column id, so read the flat key directly.
    if (evalId.includes("**")) {
      return {
        headerName: displayName,
        field: evalId,
        flex: 1,
        minWidth: 140,
        hide: item.is_visible === false,
        headerComponent: CallLogsHeaderCellRenderer,
        headerComponentParams: { displayName, targetType: item.target_type },
        valueGetter: (params) => {
          const v = params.data?.[evalId];
          return v === null || v === undefined || v === "" ? null : Number(v);
        },
        // Reuse the trace list's eval cell for identical rendering (percentage
        // + interpolated background). The per-choice value is numeric, so it
        // takes the numeric-percentage path.
        cellRenderer: (params) => (
          <EvaluationCell
            value={params.value}
            column={{
              outputType: item.output_type,
              reverseOutput: item.reverse_output,
            }}
          />
        ),
      };
    }

    // CHOICES `**` ids never resolve to an eval config, so the backend
    // returns a matches-nothing subquery (query_builders/filters.py:1423).
    const normalizedOutput = String(item.output_type || "")
      .toUpperCase()
      .replace(/[/ ]/g, "_");
    const isFilterableEval =
      !isReason && ["SCORE", "PASS_FAIL"].includes(normalizedOutput);
    const EvalCell = (params) => {
      const evalData = params?.data?.eval_outputs?.[dataKey] || {};
      if (isReason) {
        const reason = evalData?.reason;
        return (
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              height: "100%",
              width: "100%",
              padding: "4px 8px",
              color: "text.primary",
            }}
          >
            {reason || "-"}
          </Box>
        );
      }
      // Project call lists send count tiles, rendered as on the Observe lists.
      if (evalData?.counts && typeof evalData.counts === "object") {
        return (
          <EvaluationCell
            value={evalData.counts}
            column={{
              outputType: item.output_type,
              choicesMap: item.choices_map,
            }}
          />
        );
      }
      // PASS_FAIL carries a numeric pass rate — route it through the score
      // (percentage) renderer so it shows "X%" instead of the pill path,
      // which string-matches "fail" and would render 0% as a false "Pass".
      const rawType = evalData?.output_type;
      const isPassFail =
        String(rawType || "")
          .toLowerCase()
          .replace(/[/ ]/g, "_") === "pass_fail";
      return (
        <EvalCellRenderer
          value={{
            ...evalData,
            type: isPassFail ? "percentage" : rawType,
            value: evalData.output,
          }}
        />
      );
    };

    return {
      headerName: displayName,
      field: `eval_outputs.${evalId}`,
      flex: 1,
      minWidth: isReason ? 240 : evalColumnMinWidth(item, 140),
      hide: item.is_visible === false,
      headerComponent: CallLogsHeaderCellRenderer,
      headerComponentParams: {
        displayName,
        targetType: isReason ? undefined : item.target_type,
      },
      valueGetter: (params) => params.data?.eval_outputs?.[dataKey] || {},
      ...(isFilterableEval && {
        context: {
          sourceColumn: {
            id: evalId,
            name: displayName,
            groupBy: "Evaluation Metrics",
            outputType: item.output_type,
          },
        },
      }),
      cellRenderer: isFilterableEval
        ? withVoiceQuickFilter(EvalCell, (params) => {
            const output = params?.data?.eval_outputs?.[dataKey]?.output;
            if (normalizedOutput !== "PASS_FAIL") return output;
            // Only 0/100 maps to a token; an averaged rate has none.
            const rate = Number(output);
            return rate === 0 || rate === 100 ? output : null;
          })
        : EvalCell,
    };
  });
};

const LoadingSkeleton = () => {
  return (
    <Skeleton
      variant="rectangular"
      width="80%"
      sx={{
        mx: 1,
        borderRadius: "4px",
      }}
      height={15}
    />
  );
};
const generateAnnotationColumnsFromConfig = (
  items = [],
  expandedMetrics = [],
) => {
  if (!items.length) {
    return [];
  }

  const grouping = {};
  for (const eachCol of items) {
    if (!grouping[eachCol?.group_by]) {
      grouping[eachCol?.group_by] = [eachCol];
    } else {
      grouping[eachCol?.group_by].push(eachCol);
    }
  }

  return Object.values(grouping).flatMap((metrics) =>
    metrics.flatMap((metric) => {
      const metricId = metric?.id;
      const displayName = metric?.name?.replace(/_/g, " ") || metricId;
      const outputType = metric?.annotation_label_type;
      const settings = metric?.settings || {};
      const answerCount = (data) => data?.annotation_outputs?.[metricId]?.count;
      const isExpanded =
        outputType === "text" || expandedMetrics.includes(metricId);

      if (!isExpanded) {
        return {
          headerName: displayName,
          field: `annotation_outputs.${metricId}`,
          flex: 1,
          minWidth: 200,
          headerComponent: AnnotationHeaderCellRenderer,
          headerComponentParams: {
            displayName: displayName,
            metricId,
            isTextType: outputType === "text",
            showActions: true,
          },
          valueGetter: (params) => {
            const metricData = params?.data?.annotation_outputs?.[metricId];
            if (!metricData) return null;
            if (metricData.score !== undefined) return metricData.score;
            const { annotators: _, ...aggregates } = metricData;
            return Object.keys(aggregates)?.length > 0 ? aggregates : null;
          },
          cellRenderer: NewAnnotationCellRenderer,
          cellRendererParams: {
            annotationType: outputType,
            isAverage: true,
            answerCount,
            settings,
          },
        };
      }

      // Expanded columns stay flat so AG Grid does not create a tall global
      // grouped-header row that makes unrelated columns look oversized.
      const metricAnnotators = Object.values(metric?.annotators || {});

      const avgColumn = {
        headerName: "Avg",
        field: `annotation_outputs.${metricId}.score`,
        flex: 1,
        minWidth: 200,
        headerComponent: AnnotationHeaderCellRenderer,
        headerComponentParams: {
          displayName,
          metricId,
          isTextType: false,
          subLabel: "Avg",
          subLabelType: "average",
          showActions: true,
        },
        valueGetter: (params) => {
          const metricData = params?.data?.annotation_outputs?.[metricId];
          if (!metricData) return null;
          if (metricData?.score !== undefined) return metricData?.score;
          const { annotators: _, ...aggregates } = metricData;
          return Object.keys(aggregates)?.length > 0 ? aggregates : null;
        },
        cellRenderer: NewAnnotationCellRenderer,
        cellRendererParams: {
          annotationType: outputType,
          isAverage: true,
          answerCount,
          settings,
        },
      };

      const annotatorColumns = metricAnnotators.map((annotator) => ({
        headerName: annotator?.user_name,
        field: `annotation_outputs.${metricId}.annotators.${annotator?.user_id}`,
        flex: 1,
        minWidth: 200,
        ...(outputType === "text" ? { wrapText: true, autoHeight: true } : {}),
        headerComponent: AnnotationHeaderCellRenderer,
        headerComponentParams: {
          displayName,
          metricId,
          isTextType: outputType === "text",
          subLabel: annotator?.user_name,
          subLabelType: "person",
          showActions: outputType === "text",
        },
        valueGetter: (params) => {
          const annotatorData =
            params?.data?.annotation_outputs?.[metricId]?.annotators?.[
              annotator.user_id
            ];
          if (!annotatorData) return null;
          if (annotatorData?.score !== undefined) return annotatorData?.score;

          return annotatorData.value ?? null;
        },
        cellRenderer: NewAnnotationCellRenderer,
        cellRendererParams: {
          annotationType: outputType,
          isAverage: false,
          settings,
        },
      }));

      return [
        ...(outputType !== "text" ? [avgColumn] : []),
        ...annotatorColumns,
      ];
    }),
  );
};

// Quick-filterable voice columns, keyed by grid field; `id` is the backend
// filter id. Anything absent either has no backend filter or its displayed
// value doesn't match what the filter compares against.
const VOICE_QUICK_FILTER_COLUMNS = {
  duration_seconds: {
    id: "duration",
    name: "Duration",
    groupBy: "System Metrics",
  },
  avg_agent_latency_ms: {
    id: "avg_agent_latency_ms",
    name: "Agent latency",
    groupBy: "System Metrics",
  },
  turn_count: {
    id: "turn_count",
    name: "Turn count",
    groupBy: "System Metrics",
  },
  agent_talk_percentage: {
    id: "agent_talk_percentage",
    name: "% agent talk",
    groupBy: "System Metrics",
  },
  user_interruption_count: {
    id: "user_interruption_count",
    name: "User interruptions",
    groupBy: "System Metrics",
  },
  ai_interruption_count: {
    id: "ai_interruption_count",
    name: "Agent interruption",
    groupBy: "System Metrics",
  },
  user_wpm: { id: "user_wpm", name: "User WPM", groupBy: "System Metrics" },
  bot_wpm: { id: "bot_wpm", name: "Agent WPM", groupBy: "System Metrics" },
  // No `groupBy` on purpose: this one is text, and the `System Metrics` branch
  // in applyQuickFilters assumes numeric — it would emit
  // `filter_value: ["customer-ended-call", ""]` into the number popover.
  ended_reason: { id: "ended_reason", name: "Ended reason" },
};

// VoiceLatencyCell displays `avg_agent_latency_ms || turnLatencyAverage`, but
// this column only filters the former — `turnLatencyAverage` is a separate
// backend column (aliased `response_time`). Suppress the affordance when the
// number on screen came from the fallback, so a click can never filter a value
// the row never displayed. Returning null hides the button.
export const getAgentLatencyFilterValue = (params) => {
  const value = Number(params?.data?.avg_agent_latency_ms);
  return Number.isFinite(value) && value > 0 ? value : null;
};

const VOICE_QUICK_FILTER_VALUE_GETTERS = {
  avg_agent_latency_ms: getAgentLatencyFilterValue,
};

const withQuickFilterIfSupported = (column) => {
  const sourceColumn = VOICE_QUICK_FILTER_COLUMNS[column.field];
  if (!sourceColumn || !column.cellRenderer) return column;
  return {
    ...column,
    context: { ...column.context, sourceColumn },
    cellRenderer: withVoiceQuickFilter(
      column.cellRenderer,
      VOICE_QUICK_FILTER_VALUE_GETTERS[column.field],
    ),
  };
};

// Generate AG Grid columns from evalOutputs
export const getCallLogsColumnDefs = (
  _rows = [],
  isLoading = false,
  agentType,
  module = null,
  config = null,
  expandedMetrics = [],
) => {
  const evalItems = [];
  const annotationItems = [];
  (config || []).forEach((item) => {
    if (item.annotation_label_type === null) evalItems.push(item);
    else annotationItems.push(item);
  });

  const evalColumns = generateEvalColumnsFromConfig(evalItems);
  const annotationColumns =
    module !== "simulate"
      ? generateAnnotationColumnsFromConfig(annotationItems, expandedMetrics)
      : [];
  const baseColumns = [
    // ── Identity ──────────────────────────────────────────────────────
    {
      headerName:
        agentType === AGENT_TYPES.CHAT ? "Chat Details" : "Call Details",
      field: "call_summary",
      flex: 2,
      minWidth: 200,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("status"),
      field: "status",
      flex: 0,
      minWidth: 100,
      width: 140,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("duration_seconds"),
      field: "duration_seconds",
      flex: 0,
      minWidth: 90,
      cellRenderer: CallLogsCellRenderer,
    },

    // ── Performance ───────────────────────────────────────────────────
    {
      headerName: voiceColumnLabel("avg_agent_latency_ms"),
      field: "avg_agent_latency_ms",
      flex: 0,
      minWidth: 140,
      cellRenderer: VoiceLatencyCell,
    },
    {
      headerName: voiceColumnLabel("turn_count"),
      field: "turn_count",
      flex: 0,
      minWidth: 110,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("talk_ratio"),
      field: "talk_ratio",
      flex: 0,
      minWidth: 120,
      cellRenderer: TalkRatioCell,
      hide: true,
    },

    // ── Resources ─────────────────────────────────────────────────────
    {
      headerName: voiceColumnLabel("gen_ai.usage.total_tokens"),
      field: "gen_ai.usage.total_tokens",
      flex: 0,
      // Fit input, output, total, and icons without clipping leading digits.
      minWidth: 300,
      cellRenderer: VoiceTokenCell,
    },
    {
      headerName: voiceColumnLabel("cost_cents"),
      field: "cost_cents",
      flex: 0,
      minWidth: 120,
      cellRenderer: VoiceCostCell,
    },

    // ── Conversation quality ──────────────────────────────────────────
    {
      headerName: voiceColumnLabel("user_interruption_count"),
      field: "user_interruption_count",
      flex: 0,
      minWidth: 140,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("ai_interruption_count"),
      field: "ai_interruption_count",
      flex: 0,
      minWidth: 140,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("ended_reason"),
      field: "ended_reason",
      flex: 1,
      minWidth: 120,
      cellRenderer: CallLogsCellRenderer,
    },

    // ── Secondary (visible, further right) ────────────────────────────
    {
      headerName: "Participant",
      field: "customer_name",
      flex: 1,
      minWidth: 120,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("call_type"),
      field: "call_type",
      flex: 0,
      minWidth: 90,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("user_wpm"),
      field: "user_wpm",
      flex: 0,
      minWidth: 110,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("bot_wpm"),
      field: "bot_wpm",
      flex: 0,
      minWidth: 110,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("agent_talk_percentage"),
      field: "agent_talk_percentage",
      flex: 0,
      minWidth: 130,
      valueGetter: (params) => {
        const direct = params.data?.agent_talk_percentage;
        if (direct != null) return direct;
        const ratio = params.data?.talk_ratio;
        if (ratio && typeof ratio === "object") return ratio.bot_pct;
        return null;
      },
      cellRenderer: CallLogsCellRenderer,
    },

    // ── Technical (hidden by default, togglable via display panel) ────
    {
      headerName: "Customer Phone",
      field: "phone_number",
      flex: 1,
      minWidth: 120,
      hide: true,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: voiceColumnLabel("call_id"),
      field: "call_id",
      flex: 1,
      minWidth: 120,
      hide: true,
      cellRenderer: CallLogsCellRenderer,
    },
    {
      headerName: "Response Time",
      field: "response_time_ms",
      flex: 0,
      minWidth: 110,
      hide: true,
      cellRenderer: CallLogsCellRenderer,
    },
  ];

  if (isLoading) {
    return baseColumns.map((column) => ({
      ...column,
      cellRenderer: LoadingSkeleton,
      valueGetter: undefined,
    }));
  }

  return [
    ...baseColumns.map(withQuickFilterIfSupported),
    ...evalColumns,
    ...annotationColumns,
  ];
};

export const useAgentsList = () => {
  const { data, isLoading, error } = useQuery({
    queryKey: ["agents"],
    queryFn: async ({ signal }) => {
      let allAgents = [];
      let page = 1;
      let totalPages = null;

      while (totalPages === null || page <= totalPages) {
        const res = await axios.get(
          `${endpoints.agentDefinitions.list}?page=${page}`,
        );

        allAgents = allAgents.concat(res.data.results);

        if (totalPages === null) {
          totalPages = res.data.total_pages;
        }

        if (page >= totalPages) {
          break;
        }

        page += 1;
      }

      return allAgents;
    },
  });
  return { agents: data || [], isLoading, error };
};

export const useCallLogs = ({
  module,
  id,
  version,
  page,
  pageLimit,
  params,
  paginationParams,
  paginationRevision = 0,
  cursorPagination,
  paginationGeneration,
  enabled = true,
}) => {
  const isProjectModule = module === "project";
  const condition = isProjectModule ? !!id : !!id && !!version;
  const queryKey = isProjectModule
    ? ["callLogs", module, id, pageLimit, params, page, paginationRevision]
    : ["callLogs", module, id, version, pageLimit, params, page];
  const getEndpoint = () =>
    isProjectModule
      ? endpoints.project.getCallLogs
      : endpoints.agentDefinitions.getCallLogs(id, version);
  const { data, isLoading, error } = useQuery({
    queryKey: queryKey,
    queryFn: async ({ signal }) => {
      const baseParams = {
        page,
        page_size: pageLimit,
        ...params,
      };
      if (isProjectModule && cursorPagination) {
        const cursorBaseParams = { page_size: pageLimit, ...params };
        const exactPage = await loadExactListPage({
          pagination: cursorPagination,
          pageNumber: page - 1,
          targetRowCount: pageLimit,
          cancellationSignal: signal,
          loadResponse: (requestSignal) =>
            readQuery(getEndpoint(), {
              params: cursorPagination.requestParams(
                page - 1,
                cursorBaseParams,
              ),
              signal: requestSignal,
            }),
          nextResponse: (cursor, requestSignal) =>
            readQuery(getEndpoint(), {
              params: listContinuationParams(cursorBaseParams, cursor),
              signal: requestSignal,
            }),
          rowsFromResponse: (response) => {
            const result = response?.data?.result || response?.data || {};
            return result.results || result.data || result.calls || [];
          },
          metadataFromResponse: (response) =>
            response?.data?.result || response?.data || {},
          rowIdentity: (row) =>
            row?.call_id || row?.id || row?.trace_id || null,
          isCurrent: () => cursorPagination.isCurrent(paginationGeneration),
        });
        const rawResponse = exactPage.response || {};
        const payload = rawResponse.data || {};
        const result = payload.result || payload;
        const exactMetadata = {
          pending: exactPage.pending,
          stale: exactPage.stale,
          isLastPage: exactPage.isLastPage,
          canPrefetch: exactPage.canPrefetch,
        };
        const mergedResult = {
          ...result,
          results: exactPage.rows,
          __exactPage: exactMetadata,
        };
        return {
          ...rawResponse,
          data: payload.result
            ? {
                ...payload,
                ...mergedResult,
                result: mergedResult,
              }
            : mergedResult,
        };
      }
      return readQuery(getEndpoint(), {
        params: paginationParams
          ? { ...params, ...paginationParams }
          : baseParams,
      });
    },
    enabled: condition && enabled,
    select: (data) => data?.data,
    // CallLogsGrid owns a concise retry/empty state. Never let a failed
    // ClickHouse-backed list request reach the global raw-error snackbar.
    meta: { errorHandled: true },
    ...(isProjectModule
      ? {
          // Exact project cursors are single-use client state. Do not replay a
          // visible page on focus, remount, reconnect, or automatic retry;
          // CallLogsGrid explicitly refreshes from a new page-one generation.
          staleTime: Infinity,
          refetchOnWindowFocus: false,
          refetchOnMount: false,
          refetchOnReconnect: false,
          retry: false,
        }
      : {
          retry: (failureCount, queryError) =>
            !isListCursorContinuationLimitError(queryError) && failureCount < 1,
        }),
  });
  return { queryKey, data, isLoading, error };
};

export const prefetchCallLogs = (
  queryClient,
  {
    module,
    id,
    version,
    page,
    pageLimit,
    params,
    paginationParams,
    paginationRevision = 0,
    cursorPagination,
    paginationGeneration,
  },
) => {
  const isProjectModule = module === "project";
  const condition = isProjectModule ? !!id : !!id && !!version;
  if (!condition) {
    return;
  }
  const endpoint = isProjectModule
    ? endpoints.project.getCallLogs
    : endpoints.agentDefinitions.getCallLogs(id, version);
  const queryKey = isProjectModule
    ? ["callLogs", module, id, pageLimit, params, page, paginationRevision]
    : ["callLogs", module, id, version, pageLimit, params, page];
  queryClient.prefetchQuery({
    queryKey,
    queryFn: async ({ signal }) => {
      const baseParams = { page, page_size: pageLimit, ...params };
      if (isProjectModule && cursorPagination) {
        const cursorBaseParams = { page_size: pageLimit, ...params };
        const exactPage = await loadExactListPage({
          pagination: cursorPagination,
          pageNumber: page - 1,
          targetRowCount: pageLimit,
          cancellationSignal: signal,
          loadResponse: (requestSignal) =>
            readQuery(endpoint, {
              params: cursorPagination.requestParams(
                page - 1,
                cursorBaseParams,
              ),
              signal: requestSignal,
            }),
          nextResponse: (cursor, requestSignal) =>
            readQuery(endpoint, {
              params: listContinuationParams(cursorBaseParams, cursor),
              signal: requestSignal,
            }),
          rowsFromResponse: (response) => {
            const result = response?.data?.result || response?.data || {};
            return result.results || result.data || result.calls || [];
          },
          metadataFromResponse: (response) =>
            response?.data?.result || response?.data || {},
          rowIdentity: (row) =>
            row?.call_id || row?.id || row?.trace_id || null,
          isCurrent: () => cursorPagination.isCurrent(paginationGeneration),
        });
        const rawResponse = exactPage.response || {};
        const payload = rawResponse.data || {};
        const result = payload.result || payload;
        const exactMetadata = {
          pending: exactPage.pending,
          stale: exactPage.stale,
          isLastPage: exactPage.isLastPage,
          canPrefetch: exactPage.canPrefetch,
        };
        const mergedResult = {
          ...result,
          results: exactPage.rows,
          __exactPage: exactMetadata,
        };
        return {
          ...rawResponse,
          data: payload.result
            ? {
                ...payload,
                ...mergedResult,
                result: mergedResult,
              }
            : mergedResult,
        };
      }
      return readQuery(endpoint, {
        params: paginationParams
          ? { ...params, ...paginationParams }
          : baseParams,
      });
    },
    // A speculative next-page failure must stay silent; the foreground read
    // renders the normal retry state if the user advances to that page.
    meta: { errorHandled: true },
  });
};

export const useCallExecutionDetail = (callExecutionId, enabled = false) => {
  return useQuery({
    queryKey: ["callExecutionDetail", callExecutionId],
    queryFn: () =>
      axios.get(endpoints.runTests.callExecutionDetail(callExecutionId)),
    enabled: !!callExecutionId && enabled,
    select: (data) => data?.data,
    staleTime: 5 * 60 * 1000,
    meta: { errorHandled: true },
  });
};

// Pass the project the call was opened from whenever it is known: the same
// trace id can exist in several projects.
export const useVoiceCallDetail = (
  traceId,
  { enabled = false, projectId, expectedSpanId } = {},
) => {
  return useQuery({
    queryKey: expectedSpanId
      ? ["voiceCallDetail", traceId, projectId, expectedSpanId]
      : projectId
        ? ["voiceCallDetail", traceId, projectId]
        : ["voiceCallDetail", traceId],
    queryFn: () =>
      axios.get(endpoints.project.getVoiceCallDetail, {
        params: {
          trace_id: traceId,
          ...(projectId ? { project_id: projectId } : {}),
          ...(expectedSpanId ? { expected_span_id: expectedSpanId } : {}),
        },
      }),
    enabled: !!traceId && enabled,
    select: (data) => data?.data?.result,
    staleTime: 5 * 60 * 1000,
    meta: { errorHandled: true },
  });
};
