import { messageBlockText } from "src/utils/message-text";

// Read own data properties only, so telemetry accessors never run.
const own = (value, key) =>
  value && typeof value === "object"
    ? Object.getOwnPropertyDescriptor(value, key)?.value
    : undefined;

/** Native OTel GenAI text parts carry `content`, not `text`. Any other part
 * (tool calls, tool responses, blobs) stays visible as safe JSON. */
export function nativePartText(part) {
  const content = own(part, "content");
  if (own(part, "type") === "text" && typeof content === "string")
    return content;
  return messageBlockText(part);
}

// Native messages have a string role and typed `parts`; Gemini parts are untyped.
function isNativeMessage(message) {
  const parts = own(message, "parts");
  return (
    typeof own(message, "role") === "string" &&
    own(message, "content") == null &&
    Array.isArray(parts) &&
    parts.every((part) => typeof own(part, "type") === "string")
  );
}

/** Display-only `{role, content}` view of a native message; the stored
 * value is never changed. Other messages are returned as they are. */
export function normalizeNativeGenAIMessage(message) {
  if (!isNativeMessage(message)) return message;
  return {
    role: own(message, "role"),
    content: own(message, "parts").map(nativePartText),
  };
}

/** Parse a column or attribute value that holds a native message array. */
export function parseNativeGenAIMessages(value) {
  let data = value;
  if (typeof data === "string") {
    // Only an array string can hold native messages; skip parsing the rest.
    if (!data.trimStart().startsWith("[")) return [];
    try {
      data = JSON.parse(data);
    } catch {
      return [];
    }
  }
  if (!Array.isArray(data) || !data.length || !data.every(isNativeMessage))
    return [];
  return data.map(normalizeNativeGenAIMessage);
}
