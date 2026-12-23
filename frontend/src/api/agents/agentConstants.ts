export { AGENT_TYPES } from "src/utils/agentTypes";

/** How a voice test call reaches the agent. */
export const VOICE_TRANSPORT = {
  WEBRTC: "webrtc",
  TELEPHONY: "telephony",
} as const;

export const VOICE_CHAT_PROVIDERS: { label: string; value: string }[] = [
  { label: "Vapi", value: "vapi" },
  { label: "Retell", value: "retell" },
  { label: "Bland.ai", value: "bland" },
  { label: "LiveKit", value: "livekit_bridge" },
  { label: "Others", value: "others" },
];

/** Returns true for any LiveKit-based provider. */
export const isLiveKitProvider = (provider: unknown): boolean =>
  provider === "livekit_bridge" || provider === "livekit";

// The longest prompt a LiveKit or phone agent can be built with; the server
// refuses a longer one.
export const AGENT_PROMPT_MAX_CHARS = 65536;

/**
 * A prompt's length as the server counts it: in characters (code points), so
 * an emoji counts once, not as the two UTF-16 units of `String.length`.
 */
export const promptLength = (prompt: unknown): number =>
  Array.from(String(prompt ?? "")).length;

/** Why a LiveKit or phone agent's prompt can't be saved, or null when it can. */
export const connectPromptError = (prompt: unknown): string | null => {
  const text = String(prompt ?? "").trim();
  if (!text) return "Add the agent's prompt";
  if (promptLength(text) > AGENT_PROMPT_MAX_CHARS)
    return `The prompt can be at most ${AGENT_PROMPT_MAX_CHARS.toLocaleString("en-US")} characters`;
  return null;
};
