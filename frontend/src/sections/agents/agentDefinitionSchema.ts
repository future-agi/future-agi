import { z } from "zod";
import {
  verifyProviderApiKey,
  verifyProviderAssistant,
} from "src/api/agents/providerAssistant";
import {
  AGENT_TYPES,
  connectPromptError,
  isLiveKitProvider,
  VOICE_TRANSPORT,
} from "./constants";

/** The fields each step of the create wizard checks before moving on. */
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

interface SchemaOptions {
  /** The provider's key and assistant ID can't be left empty. */
  keysRequired?: boolean;
  /** Set when an existing agent is saved. */
  agentDefinitionId?: string;
  agentKind?: string | null;
}

const isBlank = (value?: string) => !value || value.trim() === "";
const E164_PATTERN = /^\+[1-9]\d{6,14}$/;
const KEEPS_TRUNK_ZERO = new Set(["39"]);

function contactNumberError(countryCode: string, number: string) {
  if (!number) return "Contact number is required for a phone simulation";
  if (!/^\d+$/.test(number)) return "Contact number must contain only digits";
  if (number.startsWith("0") && !KEEPS_TRUNK_ZERO.has(countryCode)) {
    return "Contact number must not start with 0 after the country code";
  }

  const fullNumber = `+${countryCode}${number}`;
  if (E164_PATTERN.test(fullNumber)) return null;

  const totalDigits = countryCode.length + number.length;
  if (totalDigits < 7) {
    return "Contact number must contain at least 7 digits including the country code";
  }
  if (totalDigits > 15) {
    return "Contact number cannot exceed 15 digits including the country code";
  }
  return null;
}

export const createAgentDefinitionSchema = ({
  keysRequired = false,
  agentDefinitionId,
  agentKind,
}: SchemaOptions = {}) => {
  const isSourceAgent = agentKind === "source";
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
      modelDetails: z.unknown().optional().nullable(),

      // LiveKit fields
      livekitUrl: z.string().optional(),
      livekitApiKey: z.string().optional(),
      livekitApiSecret: z.string().optional(),
      livekitAgentName: z.string().optional(),
      livekitConfigJson: z.unknown().optional().nullable(),
      // Only the lower bound is checked here. The upper one is the
      // organisation's own limit: the field shows it and the server enforces it.
      livekitMaxConcurrency: z.coerce
        .number()
        .min(1, "Must be at least 1")
        .optional()
        .nullable(),
    })
    .superRefine(async (data, ctx) => {
      const refuse = (field: string, message: string) =>
        ctx.addIssue({ path: [field], message, code: "custom" });
      const isVoice = data.agentType === AGENT_TYPES.VOICE;
      const isLiveKit = isLiveKitProvider(data.provider);
      const isPhoneCall = data.voiceTransport === VOICE_TRANSPORT.TELEPHONY;
      const contactNumber = data.contactNumber?.trim() ?? "";

      // LiveKit authenticates with livekit_api_key/secret and has no Assistant
      // ID, so it is exempt from the provider-key requirement.
      if (keysRequired && !isLiveKit) {
        if (!data.assistantId)
          refuse("assistantId", "Assistant ID is required");
        if (!data.apiKey) refuse("apiKey", "API key is required");
      }

      // The transport toggle decides whether a phone number is collected at
      // all, so a number left behind for a web call isn't checked.
      if (isVoice && !isLiveKit && isPhoneCall) {
        const countryCode = data.countryCode ?? "";
        if (!countryCode.trim()) {
          refuse(
            "countryCode",
            "Country code is required for a phone simulation",
          );
        } else if (!/^\d+$/.test(countryCode)) {
          refuse("countryCode", "Country code must contain only digits");
        } else if (countryCode.startsWith("0")) {
          refuse(
            "countryCode",
            "Country code must start with a digit from 1 to 9",
          );
        }
        const countryCodeIsValid =
          /^\d+$/.test(countryCode) && !countryCode.startsWith("0");
        const numberError =
          !countryCode || countryCodeIsValid
            ? contactNumberError(countryCode, contactNumber)
            : null;
        if (numberError) refuse("contactNumber", numberError);
      }

      // A new LiveKit or phone agent's prompt is never read from the agent
      // itself: its builds are written from this one. An empty one is refused
      // above. An "others" agent is a phone agent only when it is reached by
      // its number, with no assistant ID, as the server reads it. Saving an
      // existing agent (one with an id) is checked as before.
      const phoneTarget =
        data.provider === "others" &&
        isPhoneCall &&
        !!contactNumber &&
        !data.assistantId?.trim();
      const promptError =
        !agentDefinitionId &&
        !isSourceAgent &&
        isVoice &&
        (isLiveKit || phoneTarget) &&
        data.description
          ? connectPromptError(data.description)
          : null;
      if (promptError) refuse("description", promptError);

      if (isLiveKit) {
        // A code agent only carries the word livekit; its credentials are not on this form.
        if (isSourceAgent) return;
        if (isBlank(data.livekitUrl)) {
          refuse("livekitUrl", "LiveKit Server URL is required");
        }
        if (isBlank(data.livekitApiKey)) {
          refuse("livekitApiKey", "LiveKit API Key is required");
        }
        if (isBlank(data.livekitApiSecret)) {
          refuse("livekitApiSecret", "LiveKit API Secret is required");
        }
        if (isBlank(data.livekitAgentName)) {
          refuse("livekitAgentName", "Agent Name is required");
        }
        return;
      }
      if (data.provider === "others") return;

      const checksProvider =
        isVoice &&
        ((!isSourceAgent && data.observabilityEnabled) ||
          keysRequired ||
          !data.inbound);
      if (!checksProvider) return;

      if (!data.authenticationMethod) {
        refuse("authenticationMethod", "Authentication method is required");
      }
      if (isBlank(data.provider)) {
        refuse("provider", "Please select a provider");
      }
      if (!data.apiKey) {
        refuse("apiKey", "API key is required");
      } else {
        try {
          await verifyProviderApiKey({
            provider: data.provider,
            apiKey: data.apiKey,
            agentDefinitionId,
          });
        } catch {
          refuse("apiKey", "Invalid API key");
        }
      }
      if (!data.assistantId) {
        refuse("assistantId", "Assistant ID is required");
      } else if (data.provider && data.apiKey) {
        try {
          await verifyProviderAssistant({
            provider: data.provider,
            apiKey: data.apiKey,
            assistantId: data.assistantId,
            agentDefinitionId,
          });
        } catch {
          refuse("assistantId", "Invalid assistant ID");
        }
      }
    });
};

export type AgentDefinitionSchema = ReturnType<
  typeof createAgentDefinitionSchema
>;

/** What the create wizard and the edit page keep in their form. */
export interface AgentFormValues extends z.input<AgentDefinitionSchema> {
  /** Form-only: the wizard's Next button waits for the LiveKit check. */
  _livekitCredentialsValid?: boolean;
}

/** The form's values once the schema has accepted them. */
export type AgentFormOutput = z.output<AgentDefinitionSchema>;

export const defaultAgentDefinitionValues: AgentFormValues = {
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
};
