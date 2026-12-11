// Short, readable summaries of an agent's tool calls for the transcripts.
// A call may be OpenAI-shaped (`function.name`, `function.arguments` as a JSON
// string) or flat (`name`, `arguments`, `result`), so every reader accepts both.

const parseMaybeJson = (value) => {
  if (typeof value !== "string") return value;
  const text = value.trim();
  if (!/^[[{]/.test(text)) return value;
  try {
    return JSON.parse(text);
  } catch {
    return value;
  }
};

export const callName = (call) => call?.name || call?.function?.name || "tool";

export const callArgs = (call) =>
  parseMaybeJson(call?.arguments ?? call?.function?.arguments);

export const callResult = (call) =>
  parseMaybeJson(call?.result ?? call?.output);

export const callDuration = (call) => call?.duration_ms ?? call?.durationMs;

/** The call's error message, or null. A tool can also report one in its result. */
export function callError(call) {
  if (call?.error) return String(call.error);
  const result = callResult(call);
  if (
    result &&
    typeof result === "object" &&
    !Array.isArray(result) &&
    typeof result.error === "string" &&
    result.error
  )
    return result.error;
  if (call?.status === "error" || call?.status === "failed") return "Failed";
  return null;
}

const shorten = (text, max = 48) =>
  text.length > max ? `${text.slice(0, max - 1)}…` : text;

/** The argument that says what the call was about: its first short string. */
export function keyArgument(args) {
  if (args == null) return "";
  if (typeof args === "string") return args.trim() ? shorten(args.trim()) : "";
  if (typeof args !== "object" || Array.isArray(args)) return "";
  const value = Object.values(args).find(
    (v) => typeof v === "string" && v.trim() && !v.includes("\n"),
  );
  return value ? `"${shorten(value.trim())}"` : "";
}

const LABEL_KEYS = ["identifier", "key", "name", "title", "id", "status"];
const labelOf = (item) => {
  if (item == null) return null;
  if (typeof item !== "object") return String(item);
  const key = LABEL_KEYS.find(
    (k) => typeof item[k] === "string" || typeof item[k] === "number",
  );
  return key ? String(item[key]) : null;
};

/**
 * The result in a few words, with a tone: `error` for a failed call, `muted`
 * when nothing came back, `default` otherwise.
 * @returns {{label: string, tone: "error"|"muted"|"default"}}
 */
export function resultSummary(call) {
  if (callError(call)) return { label: "Failed", tone: "error" };
  const result = callResult(call);
  if (result === undefined || result === null)
    return { label: "No result", tone: "muted" };
  if (Array.isArray(result)) {
    if (!result.length) return { label: "No results", tone: "muted" };
    if (result.length === 1)
      return {
        label: shorten(labelOf(result[0]) || "1 item", 32),
        tone: "default",
      };
    return { label: `${result.length} items`, tone: "default" };
  }
  if (typeof result === "object") {
    if (!Object.keys(result).length) return { label: "Empty", tone: "muted" };
    const label = labelOf(result);
    if (label) return { label: shorten(label, 32), tone: "default" };
    // `{ candidates: [...] }`: the one list it holds says what came back.
    const lists = Object.entries(result).filter(([, v]) => Array.isArray(v));
    if (lists.length === 1)
      return {
        label: shorten(`${lists[0][0]} · ${lists[0][1].length}`, 32),
        tone: lists[0][1].length ? "default" : "muted",
      };
    return { label: "Done", tone: "default" };
  }
  if (typeof result === "string" && !result.trim())
    return { label: "Empty", tone: "muted" };
  return {
    label: shorten(String(result).replace(/\s+/g, " "), 32),
    tone: "default",
  };
}

/** "find_similar_tickets ×4 · list_teams · create_ticket", in first-seen order. */
export function namesSummary(calls) {
  const counts = new Map();
  calls.forEach((call) => {
    const name = callName(call);
    counts.set(name, (counts.get(name) || 0) + 1);
  });
  return [...counts]
    .map(([name, n]) => (n > 1 ? `${name} ×${n}` : name))
    .join(" · ");
}

const callText = (call) => {
  try {
    return JSON.stringify([
      callName(call),
      callArgs(call),
      callResult(call),
      callError(call),
    ]).toLowerCase();
  } catch {
    return callName(call).toLowerCase();
  }
};

/** Whether the search text appears anywhere in the call. */
export const callMatches = (call, query) =>
  Boolean(query?.trim()) && callText(call).includes(query.trim().toLowerCase());

/** Name, arguments, result and error, as pretty JSON for the clipboard. */
export const callClipboardText = (call) =>
  JSON.stringify(
    {
      name: callName(call),
      arguments: callArgs(call) ?? null,
      result: callResult(call) ?? null,
      ...(callError(call) ? { error: callError(call) } : {}),
    },
    null,
    2,
  );
