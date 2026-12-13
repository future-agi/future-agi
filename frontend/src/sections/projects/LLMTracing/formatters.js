/**
 * Formatting utilities for trace list cell renderers.
 * Pure functions — no React, no side effects.
 */
import { formatUsdCost } from "src/utils/format-usd-cost";

/**
 * Format milliseconds into a human-readable latency string.
 * @param {number|null} ms - Latency in milliseconds
 * @returns {string} Formatted latency ("500ms", "1.5s", "1m 5s", or "-")
 */
export function formatLatency(ms) {
  if (ms == null || isNaN(ms)) return "-";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)}s`;
  // Round to whole seconds before splitting, so 119.6s reads "2m", not "1m 60s".
  const totalSeconds = Math.round(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return seconds > 0 ? `${minutes}m ${seconds}s` : `${minutes}m`;
}

/**
 * Drop binary float noise from a cost that arrives as a JSON number: the
 * twelve-significant-digit rule formatCost explains below. The trace and span
 * grids' cost cell uses it too, so grid and drawer read the same amount.
 * Decimal strings and other values pass through unchanged.
 * @param {number|string|null} value - Cost in USD
 * @returns {number|string|null} The value, a float cut to 12 digits
 */
export function withoutFloatNoise(value) {
  return typeof value === "number" && Number.isFinite(value)
    ? Number(value.toPrecision(12))
    : value;
}

/**
 * Format a USD cost for the trace, session and user views.
 * A cost that arrives as a JSON number is a float, and a summed one (a trace,
 * session or user total) carries binary noise such as 0.000042000000000000004.
 * Twelve significant digits drop that noise and keep every sub-cent digit a
 * price can produce: the same rule as the partial-cost label
 * (formatKnownSubtotal). Decimal strings keep every digit.
 * @param {number|string|null} value - Cost in USD
 * @param {string} [missing] - Text for a missing cost (defaults to "-")
 * @returns {string} Formatted cost ("$0.000042", "$1.20", or "-")
 */
export function formatCost(value, missing) {
  return formatUsdCost(withoutFloatNoise(value), missing);
}

/**
 * Format a token count into a readable string.
 * @param {number|null} count - Token count
 * @returns {string} Formatted count ("1,234", "12.3K", or "-")
 */
export function formatTokenCount(count) {
  if (count == null || isNaN(count)) return "-";
  if (count >= 10000) return `${(count / 1000).toFixed(1)}K`;
  return count.toLocaleString();
}

const parseJsonValue = (value) => {
  if (typeof value !== "string") return value;
  if (!/^\s*[[{]/.test(value)) return null;
  try {
    return JSON.parse(value);
  } catch {
    return null;
  }
};

const joinText = (texts, separator) =>
  texts.filter((t) => typeof t === "string" && t.trim()).join(separator) ||
  null;

/**
 * Pull the reply text out of a raw Anthropic, OpenAI (Chat Completions or
 * Responses) or Gemini response object, as the traceAI SDKs record it.
 * @param {object|string|null} value - The span's raw output
 * @returns {string|null} The reply text, or null for any other shape or a
 *   turn with no text (tool calls only), so the caller keeps the raw JSON
 */
export function getLlmReplyText(value) {
  const res = parseJsonValue(value);
  if (!res || typeof res !== "object") return null;

  // Anthropic: text blocks only, so thinking and tool_use blocks are skipped.
  if (res.type === "message" && Array.isArray(res.content)) {
    const blocks = res.content.filter((b) => b?.type === "text");
    return joinText(
      blocks.map((b) => b.text),
      "\n\n",
    );
  }
  if (res.object === "chat.completion" && Array.isArray(res.choices)) {
    return joinText([res.choices[0]?.message?.content], "");
  }
  if (res.object === "response" && Array.isArray(res.output)) {
    const parts = res.output
      .filter((item) => item?.type === "message")
      .flatMap((item) => item.content || [])
      .filter((c) => c?.type === "output_text");
    return joinText(
      parts.map((c) => c.text),
      "\n\n",
    );
  }
  // Gemini splits one reply across parts; thought parts are its thinking.
  if (Array.isArray(res.candidates)) {
    const parts = res.candidates[0]?.content?.parts || [];
    return joinText(
      parts.filter((p) => !p?.thought).map((p) => p?.text),
      "",
    );
  }
  return null;
}

const messageText = (message) => {
  const content = message.content ?? message.parts;
  if (typeof content === "string") return joinText([content], "");
  if (!Array.isArray(content)) return null;
  return joinText(
    content.map((part) => part?.text),
    "\n\n",
  );
};

/**
 * Pull the last user message out of a raw LLM request: a messages list, an
 * OpenAI or Anthropic request body, an OpenAI Responses input or Gemini contents.
 * @param {object|string|null} value - The span's raw input
 * @returns {string|null} The message text, or null for any other shape, so
 *   the caller keeps the raw JSON
 */
export function getLlmPromptText(value) {
  const req = parseJsonValue(value);
  if (!req || typeof req !== "object") return null;
  if (req.model && typeof req.input === "string")
    return joinText([req.input], "");
  const messages = Array.isArray(req)
    ? req
    : req.messages ?? req.contents ?? req.input;
  if (!Array.isArray(messages)) return null;
  // Tool results come back as user turns with no text, so look further back.
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const text = messages[i]?.role === "user" ? messageText(messages[i]) : null;
    if (text) return text;
  }
  return null;
}

/** Text for an input or output cell, or null to keep the raw value. */
export const getLlmCellText = (field, value) => {
  if (field === "output") return getLlmReplyText(value);
  if (field === "input") return getLlmPromptText(value);
  return null;
};
