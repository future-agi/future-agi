import { pinCodeOptions } from "src/components/agent-definitions/helper";
import type { AgentVersionCreateRequestApi } from "src/generated/api-contracts/api.schemas";
import type { AgentFormValues } from "./agentDefinitionSchema";
import { transportFromContactNumber } from "./constants";

/** An agent version as the edit form reads it. */
export interface AgentVersionDetails {
  id?: string;
  api_key?: string | null;
  configuration_snapshot?:
    | (AgentVersionCreateRequestApi & {
        has_vapi_public_key?: boolean;
        username?: string;
        password?: string;
        token?: string;
      })
    | null;
}

function splitContactNumber(contactNumber: string) {
  if (contactNumber.startsWith("+")) {
    const longestFirst = [...(pinCodeOptions ?? [])].sort(
      (a, b) => b.value.length - a.value.length,
    );
    const match = longestFirst.find(({ value }) =>
      contactNumber.startsWith(`+${value}`),
    );
    if (match) {
      return {
        countryCode: match.value,
        localNumber: contactNumber.slice(match.value.length + 1),
      };
    }
  }
  return { countryCode: "", localNumber: contactNumber };
}

function roomConfigText(config: unknown) {
  if (!config) return "";
  if (typeof config === "string") return config;
  if (typeof config === "object" && Object.keys(config).length === 0) return "";
  return JSON.stringify(config, null, 2);
}

export const getAgentFormValues = (
  agentDetails?: AgentVersionDetails | null,
): AgentFormValues => {
  const snapshot = agentDetails?.configuration_snapshot || {};
  const savedNumber = snapshot.contact_number || "";
  const { countryCode, localNumber } = splitContactNumber(savedNumber);

  return {
    // Basic Information
    agentName: snapshot.agent_name || "",
    agentType: snapshot.agent_type || "",
    languages: snapshot.languages ?? ["en"],

    // Configuration
    provider: snapshot.provider?.toLowerCase() || "",
    assistantId: snapshot.assistant_id || "",
    authenticationMethod: snapshot.authentication_method || "",
    apiKey: agentDetails?.api_key ?? "",
    // The Vapi public key is write-only: the form never holds the saved key,
    // only whether one is saved.
    vapiPublicKey: "",
    removeVapiPublicKey: false,
    hasVapiPublicKey: snapshot.has_vapi_public_key === true,
    observabilityEnabled: snapshot.observability_enabled ?? false,
    token: snapshot.token || "",
    username: snapshot.username || "",
    password: snapshot.password || "",
    model: snapshot.model || "",
    modelDetails: snapshot.model_details || null,

    // Behaviour
    description: snapshot.description || "",
    knowledgeBase: snapshot.knowledge_base || "",
    countryCode,
    contactNumber: localNumber,
    voiceTransport: transportFromContactNumber(savedNumber),
    inbound: snapshot.inbound ?? true,
    // Explicit toggle when set; for legacy agents (null) fall back to the
    // direction the inbound/outbound heuristic implied (inbound -> simulator
    // opens -> agent does NOT speak first) so editing an old agent doesn't flip
    // its behaviour.
    targetSpeaksFirst:
      snapshot.target_speaks_first ?? !(snapshot.inbound ?? true),
    commitMessage: snapshot.commit_message || "",

    // LiveKit fields
    livekitUrl: snapshot.livekit_url || "",
    livekitApiKey: snapshot.livekit_api_key || "",
    livekitApiSecret: snapshot.livekit_api_secret || "",
    livekitAgentName: snapshot.livekit_agent_name || "",
    livekitConfigJson: roomConfigText(snapshot.livekit_config_json),
    livekitMaxConcurrency: snapshot.livekit_max_concurrency ?? 5,
  };
};
