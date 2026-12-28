import logger from "src/utils/logger";
import type { AgentVersionCreateRequestApi } from "src/generated/api-contracts/api.schemas";
import type { AgentFormOutput } from "./agentDefinitionSchema";
import {
  AGENT_TYPES,
  isLiveKitProvider,
  supportsConcurrency,
  VOICE_TRANSPORT,
} from "./constants";

const DEFAULT_MAX_CONCURRENCY = 5;

/** The body both requests share; every field is optional in it. */
type AgentDefinitionPayload = AgentVersionCreateRequestApi & {
  headers?: AgentFormOutput["headers"];
};

/** How a request is built from the form, where the two of them differ. */
interface PayloadRules {
  /**
   * A cleared field is sent, so that it is cleared on the agent too. Without
   * this it is left out, which a new agent takes as not set.
   */
  sendsCleared: boolean;
  /** The number is sent only for a phone call, not whenever one was typed. */
  numberFollowsTransport: boolean;
  sendsVapiPublicKey: boolean;
  dropsBlankHeaders: boolean;
}

/** Creating an agent. */
export const NEW_AGENT: PayloadRules = {
  sendsCleared: false,
  numberFollowsTransport: false,
  sendsVapiPublicKey: false,
  dropsBlankHeaders: false,
};

/** Saving an agent as a new version, which keeps whatever is left out. */
export const NEW_VERSION: PayloadRules = {
  sendsCleared: true,
  numberFollowsTransport: true,
  sendsVapiPublicKey: true,
  dropsBlankHeaders: true,
};

function fullContactNumber(data: AgentFormOutput, rules: PayloadRules) {
  const number = (data.contactNumber ?? "").trim();
  const full = data.countryCode ? `+${data.countryCode}${number}` : number;
  if (rules.numberFollowsTransport) {
    return data.voiceTransport === VOICE_TRANSPORT.TELEPHONY ? full : "";
  }
  return isLiveKitProvider(data.provider) && !number ? "" : full;
}

function roomConfig(value: unknown): unknown {
  if (typeof value !== "string") return value || {};
  if (!value.trim()) return {};
  try {
    return JSON.parse(value);
  } catch (error) {
    logger.error("Failed to parse livekit_config_json", error);
    return {};
  }
}

function voiceFields(data: AgentFormOutput, rules: PayloadRules) {
  return {
    provider: data.provider,
    authentication_method: "api_key",
    api_key: data.apiKey,
    assistant_id: data.assistantId,
    observability_enabled: data.observabilityEnabled,
    // Empty means a web call: the server reads the call mode from the number.
    contact_number: fullContactNumber(data, rules),
    ...(supportsConcurrency(data.provider) && {
      livekit_max_concurrency:
        parseInt(String(data.livekitMaxConcurrency), 10) ||
        DEFAULT_MAX_CONCURRENCY,
    }),
    ...(isLiveKitProvider(data.provider) && {
      livekit_url: data.livekitUrl,
      livekit_api_key: data.livekitApiKey,
      livekit_api_secret: data.livekitApiSecret,
      livekit_agent_name: data.livekitAgentName,
      livekit_config_json: roomConfig(data.livekitConfigJson),
    }),
    ...(rules.sendsVapiPublicKey &&
      data.provider === "vapi" && {
        // Blank keeps the saved key; null removes it.
        vapi_public_key: data.removeVapiPublicKey
          ? null
          : (data.vapiPublicKey ?? "").trim(),
      }),
  };
}

function chatFields(
  data: AgentFormOutput,
  rules: PayloadRules,
  isSourceAgent: boolean,
) {
  const headers = rules.dropsBlankHeaders
    ? data.headers?.filter(({ key, value }) => key.trim() && value.trim())
    : data.headers;
  return {
    model: data.model,
    model_details: data.modelDetails,
    ...(headers?.length && { headers }),
    ...(isSourceAgent && { observability_enabled: data.observabilityEnabled }),
  };
}

/**
 * The request body for an agent form. A form keeps every provider's fields, so
 * only the ones that apply to this agent are sent.
 */
export function buildAgentDefinitionPayload(
  data: AgentFormOutput,
  {
    rules,
    isSourceAgent = false,
  }: { rules: PayloadRules; isSourceAgent?: boolean },
): AgentDefinitionPayload {
  const fields = {
    agent_type: data.agentType,
    agent_name: data.agentName,
    languages: data.languages,
    description: data.description,
    knowledge_base: data.knowledgeBase || null,
    inbound: data.inbound,
    target_speaks_first: data.targetSpeaksFirst,
    commit_message: data.commitMessage,
    ...(data.agentType === AGENT_TYPES.VOICE
      ? voiceFields(data, rules)
      : chatFields(data, rules, isSourceAgent)),
  };

  const isSent = ([name, value]: [string, unknown]) => {
    if (value === undefined) return false;
    if (value === null) return rules.sendsCleared;
    if (value !== "") return true;
    // Left out, an empty number would keep the saved one, and a code agent's
    // empty prompt would keep the definition's placeholder text.
    return (
      rules.sendsCleared &&
      (name === "contact_number" || (name === "description" && isSourceAgent))
    );
  };
  return Object.fromEntries(Object.entries(fields).filter(isSent));
}
