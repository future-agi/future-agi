import { AGENT_TYPES } from "src/sections/agents/constants";

export const CallType = {
  INBOUND: "Inbound",
  OUTBOUND: "Outbound",
};

export const CallStatus = {
  COMPLETED: "completed",
  FAILED: "failed",
  PENDING: "pending",
  REGISTERED: "registered",
  ONGOING: "ongoing",
  CANCELLED: "cancelled",
};

export const CallSentimentOptions = {
  POSITIVE: "Positive",
  NEGATIVE: "Negative",
  NEUTRAL: "Neutral",
};

const extractMessageText = (value) => {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  if (typeof value === "object") {
    if (typeof value.content === "string") return value.content;
    if (typeof value.text === "string") return value.text;
    try {
      return JSON.stringify(value);
    } catch {
      return "";
    }
  }
  return "";
};

export const getContentMessage = (
  transcript,
  simulationCallType = transcript?.simulation_call_type ??
    transcript?.simulationCallType,
) => {
  if (!transcript) return "";

  const fallback =
    transcript?.content ??
    transcript?.raw_content ??
    transcript?.rawContent ??
    "";

  if (simulationCallType === AGENT_TYPES.CHAT) {
    const firstMessage = Array.isArray(transcript?.messages)
      ? transcript.messages[0]
      : undefined;
    const extracted = extractMessageText(firstMessage);
    if (extracted) return extracted;
    return typeof fallback === "string" ? fallback : "";
  }

  return extractMessageText(fallback);
};
