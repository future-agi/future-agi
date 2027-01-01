import { extractPartImageSrc } from "src/components/multimodal/extractMediaSrc";
import {
  messageBlockText,
  serializeMessageValue,
} from "src/utils/message-text";

// Read own data properties only, so telemetry accessors never run.
const own = (value, key) =>
  value && typeof value === "object"
    ? Object.getOwnPropertyDescriptor(value, key)?.value
    : undefined;

// Only an array or object string is parsed; other text holds no messages.
function parseContainer(value) {
  if (typeof value !== "string") return value;
  if (!/^\s*[[{]/.test(value)) return undefined;
  try {
    return JSON.parse(value);
  } catch {
    return undefined;
  }
}

/** A fenced Markdown block: JSON indented by 2, or other text as sent. The
 * fence is longer than any run of backticks inside it. */
function fencedBlock(value) {
  // JSON.parse can round a number this long, so such text stays as sent.
  const parsed =
    typeof value === "string" && !/\d[\d.]{15}/.test(value)
      ? parseContainer(value) ?? value
      : value;
  const isText = typeof parsed === "string" && parsed !== "";
  const body = isText ? parsed : serializeMessageValue(parsed, 2);
  const longestRun = (body.match(/`+/g) ?? []).reduce(
    (longest, run) => Math.max(longest, run.length),
    2,
  );
  const fence = "`".repeat(longestRun + 1);
  return `${fence}${isText ? "" : "json"}\n${body}\n${fence}`;
}

// One line of text with no Markdown of its own.
const plainLine = (text) =>
  text
    .trim()
    .replace(/\s+/g, " ")
    .replace(/[\\`*_~[<&]/g, "\\$&");

const hasNativeText = (part) =>
  ["text", "reasoning"].includes(own(part, "type")) &&
  typeof own(part, "content") === "string";

/** A tool call or tool response. Message lists keep these parts as objects, so
 * each view can choose how to show them. A `tool_call` block with `args` is
 * another provider's shape. */
export function isNativeToolPart(part) {
  const type = own(part, "type");
  if (type !== "tool_call") return type === "tool_call_response";
  const name = own(part, "name");
  return (
    typeof name === "string" &&
    name.trim() !== "" &&
    own(part, "args") === undefined
  );
}

const isNativePart = (part) => hasNativeText(part) || isNativeToolPart(part);

/** Markdown for one message part. Native OTel GenAI text and reasoning parts
 * carry `content`, not `text`. A tool call shows its name and arguments, and a
 * tool response shows its response. Any other part (blobs, files) stays visible
 * as safe JSON. */
export function nativePartText(part) {
  if (hasNativeText(part) && !own(part, "text")) return own(part, "content");
  if (!isNativeToolPart(part)) return messageBlockText(part);
  // A part without the expected field is shown whole, so nothing is hidden.
  if (own(part, "type") === "tool_call_response")
    return fencedBlock(own(part, "response") ?? part);
  const args = fencedBlock(own(part, "arguments") ?? part);
  return `**${plainLine(own(part, "name"))}**\n\n${args}`;
}

// Native messages keep tool calls in their parts. One with separate tool calls,
// as a list or as `tool_calls.0.*` keys, is left to the views that show those.
const isMessage = (message) =>
  typeof own(message, "role") === "string" &&
  !Object.keys(message).some(
    (key) => /^tool_?calls(\.|$)/i.test(key) && own(message, key) != null,
  );

// The typed parts of a message: under `parts` as sent, `content` as stored.
function typedParts(message) {
  const parts = own(message, "content") ?? own(message, "parts");
  return isMessage(message) &&
    Array.isArray(parts) &&
    parts.every((part) => typeof own(part, "type") === "string")
    ? parts
    : undefined;
}

// Gemini parts are untyped. Other providers also type their blocks, so parts
// are native only when one of them has a native shape. The rest may be blobs.
const isNativeMessage = (message) =>
  typedParts(message)?.some(isNativePart) ?? false;

const isPlainMessage = (message) =>
  isMessage(message) && typeof own(message, "content") === "string";

function displayMessage(message) {
  const parts = typedParts(message);
  if (!parts) return message;
  return {
    role: own(message, "role"),
    name: own(message, "name"),
    tool_call_id: own(message, "tool_call_id"),
    content: parts.map((part) =>
      isNativeToolPart(part) || extractPartImageSrc(part)
        ? part
        : nativePartText(part),
    ),
  };
}

/** Display-only view of a native message, with its parts under `content`; the
 * stored value is never changed. Typed `parts` without `content` are shown the
 * same way, native or not. Other messages are returned as they are. */
export function normalizeNativeGenAIMessage(message) {
  return own(message, "content") == null || isNativeMessage(message)
    ? displayMessage(message)
    : message;
}

/** Parse a column or attribute value that holds native messages: an array, or
 * one message stored as an object. The value is read whole or not at all:
 * plain text messages may sit beside native ones, any other record may not. */
export function parseNativeGenAIMessages(value) {
  const data = parseContainer(value);
  const messages = Array.isArray(data) ? data : [data];
  if (
    !messages.some(isNativeMessage) ||
    !messages.every(
      (message) => isNativeMessage(message) || isPlainMessage(message),
    )
  )
    return [];
  return messages.map(displayMessage);
}

/** Native messages from the span attributes. System instructions arrive as a
 * separate part list and come first, as they do in a stored input column. */
export function nativeAttributeMessages(attributes, type) {
  const messages = parseNativeGenAIMessages(
    attributes[`gen_ai.${type}.messages`],
  );
  if (type !== "input" || !messages.length) return messages;
  const parts = parseContainer(attributes["gen_ai.system_instructions"]);
  const system = { role: "system", parts };
  return parts?.length && typedParts(system)
    ? [displayMessage(system), ...messages]
    : messages;
}
