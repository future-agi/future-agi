import axios, { endpoints } from "src/utils/axios";
import logger from "../../utils/logger";
import { useInfiniteQuery } from "@tanstack/react-query";
import { useState } from "react";
import { useDebounce } from "src/hooks/use-debounce";

/**
 * Search + pagination state for a server-paginated, searchable list.
 *
 * Resets to page 1 whenever the debounced search term changes: the filtered
 * result set can have fewer pages than the current page, and requesting a
 * page that no longer exists makes the backend answer "Invalid page." (#1485)
 * The reset happens during render, not in an effect, so a query keyed on the
 * returned state never fires for the new term with the old page.
 */
export function useSearchedPagination(delay = 500, pageSize = 10) {
  const [search, setSearch] = useState("");
  const debouncedSearch = useDebounce(search, delay);
  const [pagination, setPagination] = useState({ page: 1, pageSize });

  const [pagedSearch, setPagedSearch] = useState(debouncedSearch);
  if (debouncedSearch !== pagedSearch) {
    setPagedSearch(debouncedSearch);
    setPagination((prev) => (prev.page === 1 ? prev : { ...prev, page: 1 }));
  }

  return { search, setSearch, debouncedSearch, pagination, setPagination };
}

/**
 * Enum for simulation source types - matches backend RunTest.SourceTypes
 * Used to differentiate which simulations to fetch from /simulate/run-tests/
 */
export const SIMULATION_TYPE = Object.freeze({
  AGENT_DEFINITION: "agent_definition",
  PROMPT: "prompt",
});

export function getVersionedEvalName(
  baseName,
  prevEvals = [],
  templateId,
  groupName,
) {
  try {
    // Filter previous evals that have same templateId and same baseName
    const sameEvalVersions = prevEvals
      .filter(
        (evalItem) =>
          evalItem.templateId === templateId &&
          evalItem.name.startsWith(baseName),
      )
      .map((evalItem) => {
        const match = evalItem.name.match(/_v(\d+)$/);
        return match ? parseInt(match[1], 10) : 0;
      });
    const nextVersion =
      sameEvalVersions.length > 0 ? Math.max(...sameEvalVersions) + 1 : 0;

    let name = baseName;
    if (groupName && nextVersion > 0) {
      name += `_${groupName}`;
    }

    if (nextVersion > 0) {
      name += `_v${nextVersion + 1}`;
    }

    return name;
  } catch (e) {
    logger.error("Versioning error:", e);
    return baseName;
  }
}
// Usage inside formatGroupMembers:
export function formatGroupMembers(groupObj, members, prevEvals = []) {
  try {
    if (!groupObj || !members) return [];
    return members.map((member) => {
      const groupMapping = groupObj?.config?.mapping || {};
      const formattedMapping = {};

      (member?.requiredKeys || []).forEach((key) => {
        formattedMapping[key] = groupMapping[key] || "";
      });

      const hasFutureEvals = member?.tags?.includes("FUTURE_EVALS");

      const newEvalName = getVersionedEvalName(
        member?.name,
        prevEvals,
        member?.evalTemplateId,
        groupObj?.name,
      );

      return {
        id: `${member?.evalTemplateId || ""}_${Date.now()}`,
        evalId: `${member?.evalTemplateId || ""}_${Date.now()}`,
        name: newEvalName || "",
        groupName: groupObj?.name || "",
        evalTemplateName: member?.name || "",
        evalRequiredKeys: member?.requiredKeys || [],
        evalTemplateTags: member?.tags || [],
        description: member?.description || "",
        optionKeys: member?.optionalKeys || [],
        isModelRequired: false,
        type: hasFutureEvals ? "futureagi_built" : "",
        templateId: member?.evalTemplateId || "",
        model: hasFutureEvals ? groupObj?.model || "" : "",
        config: {
          mapping: formattedMapping,
          config: groupObj?.config?.config || {},
          reasonColumn: groupObj?.config?.reasonColumn ?? false,
        },
        errorLocalizer: groupObj?.errorLocalizer ?? false,
        kbId: groupObj?.kbId || "",
        run: groupObj?.run ?? false,
      };
    });
  } catch (e) {
    logger.error("Formatting error:", e);
    return [];
  }
}
// Base eval columns use dot-hierarchy keys matching the backend
// TRANSCRIPT_DOT_ALIASES in simulate/temporal/activities/xl.py. Legacy
// underscore saved configs still resolve via the backward-compat
// `known_keys` branches in _run_single_evaluation.
export const voiceEvalColumns = [
  { field: "call.transcript", headerName: "call.transcript", dataType: "text" },
  {
    field: "call.voice_recording",
    headerName: "call.voice_recording",
    dataType: "audio",
  },
  {
    field: "call.assistant_recording",
    headerName: "call.assistant_recording",
    dataType: "audio",
  },
  {
    field: "call.customer_recording",
    headerName: "call.customer_recording",
    dataType: "audio",
  },
  {
    field: "call.stereo_recording",
    headerName: "call.stereo_recording",
    dataType: "audio",
  },
  {
    field: "call.agent_prompt",
    headerName: "call.agent_prompt",
    dataType: "text",
  },
];

// Voice providers that return a single combined (mono-mixed) recording
// without per-channel (assistant/customer/stereo) separation.
export const COMBINED_ONLY_RECORDING_PROVIDERS = new Set([
  "bland",
  "eleven_labs",
  "elevenlabs",
  "twilio",
  "twilio_calls",
]);

export const PER_CHANNEL_RECORDING_FIELDS = new Set([
  "call.assistant_recording",
  "call.customer_recording",
  "call.stereo_recording",
  "call.stereo_recording_url",
  "assistant_recording",
  "customer_recording",
  "stereo_recording",
  "stereo_recording_url",
]);

export const isCombinedOnlyRecordingProvider = (provider) => {
  if (!provider || typeof provider !== "string") return false;
  return COMBINED_ONLY_RECORDING_PROVIDERS.has(provider.trim().toLowerCase());
};

const normalizeRecordingFieldVariants = (field) => {
  if (!field || typeof field !== "string") return [];
  const trimmed = field.trim();
  if (!trimmed) return [];
  if (trimmed.startsWith("call.")) {
    return [trimmed, trimmed.slice("call.".length)];
  }
  return [trimmed, `call.${trimmed}`];
};

export const extractMappedRecordingFields = (mapping) => {
  if (!mapping || typeof mapping !== "object") return [];
  const fields = [];
  const collect = (obj) => {
    if (!obj || typeof obj !== "object") return;
    for (const val of Object.values(obj)) {
      if (typeof val === "string" && val.trim()) {
        fields.push(val.trim());
      }
    }
  };
  if (Array.isArray(mapping)) {
    for (const item of mapping) {
      collect(item?.config?.mapping || item?.mapping || item);
    }
  } else {
    collect(mapping);
  }
  return fields;
};

/**
 * Mirrors backend `use_customer_account = is_outbound and not is_web_bridge`
 * in `futureagi/ee/voice/temporal/activities/voice_large.py`.
 *
 * Returns true ONLY when the agent uses a combined-only provider AND the call
 * is explicitly outbound AND not routed over a web bridge. When direction is
 * unknown (missing/null/undefined), returns false so per-channel fields stay
 * visible.
 */
export const usesCombinedOnlyVoiceRecording = (context) => {
  if (!context || typeof context !== "object") return false;
  const provider =
    context.provider ?? context.agent_provider ?? context.agentProvider ?? null;
  if (!isCombinedOnlyRecordingProvider(provider)) return false;

  let isOutbound = null;
  if (typeof context.inbound === "boolean") {
    isOutbound = !context.inbound;
  } else if (typeof context.is_outbound === "boolean") {
    isOutbound = context.is_outbound;
  } else if (typeof context.isOutbound === "boolean") {
    isOutbound = context.isOutbound;
  } else {
    const rawDirection =
      context.call_direction ??
      context.callDirection ??
      context.call_type ??
      context.callType;
    if (typeof rawDirection === "string") {
      const normalized = rawDirection.trim().toLowerCase();
      if (normalized === "outbound") isOutbound = true;
      else if (normalized === "inbound") isOutbound = false;
    }
  }
  if (isOutbound !== true) return false;

  if (context.is_web_bridge === true || context.isWebBridge === true) {
    return false;
  }
  if (context.bridge_type || context.bridgeType) {
    return false;
  }
  const connectionType = context.connection_type ?? context.connectionType;
  if (
    typeof connectionType === "string" &&
    connectionType.trim().toLowerCase().startsWith("web_")
  ) {
    return false;
  }
  const contactNumber = context.contact_number ?? context.contactNumber;
  const hasContactNumber =
    typeof contactNumber === "string" && contactNumber.trim().length > 0;
  const hasAssistantId = Boolean(
    (context.assistant_id ?? context.assistantId ?? "").toString().trim(),
  );
  const hasApiCreds = Boolean(
    context.api_key ||
      context.apiKey ||
      context.has_api_key ||
      context.hasApiKey ||
      context.has_vapi_public_key ||
      context.hasVapiPublicKey,
  );
  // Matches voice_small.py SIP-vs-web-bridge rule: no contact_number + explicit
  // assistant_id + API credentials routes through a web bridge.
  if (
    "contact_number" in context &&
    !hasContactNumber &&
    hasAssistantId &&
    hasApiCreds
  ) {
    return false;
  }

  return true;
};

export const getVoiceEvalColumnsForProvider = (
  context,
  { preservedFields = [] } = {},
) => {
  if (!usesCombinedOnlyVoiceRecording(context)) return voiceEvalColumns;
  const preserved = new Set();
  for (const field of preservedFields || []) {
    for (const variant of normalizeRecordingFieldVariants(field)) {
      preserved.add(variant);
    }
  }
  return voiceEvalColumns.filter(
    (col) =>
      !PER_CHANNEL_RECORDING_FIELDS.has(col.field) || preserved.has(col.field),
  );
};

export const useAgentDefinitions = (
  agentType = null,
  agentDefinitionId = null,
) => {
  const {
    data,
    isFetchingNextPage,
    fetchNextPage,
    isPending,
    hasNextPage,
    isLoading,
  } = useInfiniteQuery({
    queryFn: ({ pageParam }) =>
      axios.get(endpoints.agentDefinitions.list, {
        params: {
          page: pageParam,
          limit: 10,
          ...(agentDefinitionId && { agent_definition_id: agentDefinitionId }),
          ...(agentType && { agent_type: agentType }),
        },
      }),
    queryKey: ["agent-definition-list", agentType, agentDefinitionId],
    getNextPageParam: ({ data }) =>
      data?.next ? data?.current_page + 1 : null,
    initialPageParam: 1,
  });

  const agentDefinitions = data?.pages.flatMap((page) => page?.data?.results);

  return {
    agentDefinitions,
    fetchNextPage,
    isFetchingNextPage,
    isPending,
    hasNextPage,
    isLoading,
  };
};

export const chatEvalColumns = [
  {
    field: "call.transcript",
    headerName: "call.transcript",
    dataType: "text",
  },
  {
    field: "call.agent_prompt",
    headerName: "call.agent_prompt",
    dataType: "text",
  },
  {
    field: "call.user_chat_transcript",
    headerName: "call.user_chat_transcript",
    dataType: "text",
  },
  {
    field: "call.assistant_chat_transcript",
    headerName: "call.assistant_chat_transcript",
    dataType: "text",
  },
];

// Fields sent with the create test event: which agent version runs, how many
// scenarios and evaluations, and the tool evaluation flag. The test's name,
// description and evaluation settings are not part of the event.
export const runTestEventFields = (payload = {}) => ({
  agent_definition_id: payload.agent_definition_id,
  agent_version: payload.agent_version,
  scenario_count: Array.isArray(payload.scenario_ids)
    ? payload.scenario_ids.length
    : 0,
  evaluation_count: Array.isArray(payload.evaluations_config)
    ? payload.evaluations_config.length
    : 0,
  enable_tool_evaluation: Boolean(payload.enable_tool_evaluation),
});
