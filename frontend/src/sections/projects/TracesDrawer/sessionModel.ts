// A session read as one conversation: its traces' turns in order, a timeline
// of the traces, and search across the turns. Pure functions over the rows the
// session query already returns (POST /tracer/trace-session/{id}/query/).
//
// Each trace's input/output is the root span's raw text. Chat apps often send
// the whole history as the input, so the user turn is the input's LAST user
// message and the agent turn the output's LAST agent message; a trace then adds
// only its new exchange.
//
// The user side (`userText`) mirrors the backend's `message_text`: an object's
// first string field among content, text, message, output, input and query,
// else a chat's last user or human message. A user message with no `content`
// reads the text of its `parts` as below, and nothing when no part has text.
//
// The agent side (`agentText`) mirrors the backend's `agent_text` and
// `_agent_reply`. No output gives nothing. An array, or one under `messages`,
// is a chat when some item is a message; it gives the content of its last
// message whose role is assistant, ai, agent, model or bot. One message object
// that is the whole output (no `messages` key; any object with a string
// `role`, or a typed or constructor object whose role is an agent role, a
// LangChain type or "user") is read the same way: an agent message gives its
// content, any other message gives nothing. A chat array with no agent message
// gives nothing. An object gives its first string field among content, text,
// message, output, answer, result and response, never `input` or `query`;
// with none, its first such field holding an object or an array is read the
// same way, and gives its JSON (without `input` or `query`) when nothing in it
// reads as a reply. An object whose `messages` hold no agent message and with
// no such field gives nothing. When nothing reads as a reply, an object
// holding `input` or `query` shows its JSON without them, so the user's
// question is never the reply; anything else shows its raw text.
//
// A message is an item with a string `role`, a LangChain or LangGraph message
// with a `type` (human, ai, ..., or a class name such as AIMessageChunk) and
// `content`, or a serialised constructor object (`lc`, `kwargs`). A role
// message with no `content` and a `parts` list reads the text of its parts
// (OTel `{type: "text", content}` or Gemini `{text}`), joined by a space.
//
// The backend's reader (tracer/services/instant_eval_rows.py) applies the same
// rules; its JSON is spaced (`{"a": 1}`) where this side's is compact.

export interface SessionTraceRow {
  trace_id: string;
  input?: unknown;
  output?: unknown;
  system_metrics?: {
    start_time?: string | null;
    total_latency_ms?: number | null;
  } | null;
}

export type TurnRole = "user" | "agent";

export interface ConversationTurn {
  // Stable within a loaded session: `${traceId}:${role}`.
  key: string;
  traceId: string;
  // The trace's position in the session (0-based), for "trace 3 of 20".
  traceIndex: number;
  role: TurnRole;
  text: string;
  startedAt: string | null;
}

const USER_ROLES = new Set(["user", "human"]);
const AGENT_ROLES = new Set(["assistant", "ai", "agent", "model", "bot"]);
const TEXT_KEYS = ["content", "text", "message", "output", "input", "query"];
// The agent side never reads `input` or `query`: those hold the user's side.
const AGENT_TEXT_KEYS = [
  "content",
  "text",
  "message",
  "output",
  "answer",
  "result",
  "response",
];
// The user's side of an output object, never shown as the reply.
const QUESTION_KEYS = ["input", "query"];
const DATA_URI = /data:[\w.+-]+\/[\w.+-]+;base64,[A-Za-z0-9+/=]*/g;
const BASE64_RUN = /[A-Za-z0-9+/=]{200,}/g;

function asText(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value) ?? "";
  } catch {
    return String(value);
  }
}

function parseJSON(text: string): unknown {
  const stripped = text.trim();
  if (stripped[0] !== "[" && stripped[0] !== "{") return undefined;
  try {
    return JSON.parse(stripped);
  } catch {
    return undefined;
  }
}

function contentText(content: unknown): string {
  return typeof content === "string" ? content : asText(content);
}

function lastMessage(messages: unknown[], roles: Set<string>): string | null {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (
      message &&
      typeof message === "object" &&
      roles.has(textOrNone((message as Record<string, unknown>).role))
    ) {
      const content = (message as Record<string, unknown>).content;
      // No content: the text of its parts, or nothing.
      return content === null || content === undefined
        ? (partsText((message as Record<string, unknown>).parts) ?? "")
        : contentText(content);
    }
  }
  return null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

// A chat is an array (or an object holding one under `messages`) in which some
// item has a role. Any other array, e.g. a list of documents or content parts,
// is not a chat.
function chatMessages(parsed: unknown): unknown[] | null {
  const messages =
    isRecord(parsed) && Array.isArray(parsed.messages)
      ? parsed.messages
      : parsed;
  if (!Array.isArray(messages)) return null;
  const hasRole = messages.some(
    (item) => isRecord(item) && typeof item.role === "string",
  );
  return hasRole ? messages : null;
}

const LANGCHAIN_TYPES = new Set([
  "human",
  "ai",
  "system",
  "tool",
  "function",
  "chat",
  "developer",
]);
// The roles that make a typed or constructor object one message.
const MESSAGE_ROLES = new Set([...AGENT_ROLES, ...LANGCHAIN_TYPES, "user"]);
// A class name in a message's `type`, or last in a constructor's `id`, reads as
// its base role.
const LANGCHAIN_CLASSES = new Map([
  ["HumanMessage", "human"],
  ["HumanMessageChunk", "human"],
  ["AIMessage", "ai"],
  ["AIMessageChunk", "ai"],
  ["SystemMessage", "system"],
  ["ToolMessage", "tool"],
  ["FunctionMessage", "function"],
  ["ChatMessage", "chat"],
]);

// Truthiness as the backend reads it: empty strings, arrays and objects, zero,
// null and false are all false.
function isTruthy(value: unknown): boolean {
  if (Array.isArray(value)) return value.length > 0;
  if (isRecord(value)) return Object.keys(value).length > 0;
  return Boolean(value);
}

interface AgentMessage {
  role: string;
  content: unknown;
}

function mapClass(name: string): string {
  return LANGCHAIN_CLASSES.get(name) ?? name;
}

// An item's role and content when it is a chat message, as the backend's
// `_as_message`: a LangChain constructor object, an object with a string
// `role`, or a LangChain message whose `type` is its role.
function asMessage(item: unknown): AgentMessage | null {
  if (!isRecord(item)) return null;
  const kwargs = item.kwargs;
  if (isTruthy(item.lc) && item.type === "constructor" && isRecord(kwargs)) {
    const ids = item.id;
    const name =
      Array.isArray(ids) && ids.length > 0
        ? textOrNone(ids[ids.length - 1])
        : "";
    // A type that is not a string stays truthy but never names a role, as
    // in the backend, where it reads as its repr.
    let named = isTruthy(kwargs.type)
      ? typeof kwargs.type === "string"
        ? kwargs.type
        : `<${jsonText(kwargs.type)}>`
      : (LANGCHAIN_CLASSES.get(name) ?? "");
    named = mapClass(named);
    if (named === "chat" && typeof kwargs.role === "string") {
      named = kwargs.role;
    }
    return { role: named, content: kwargs.content };
  }
  const role = item.role;
  const kind = typeof item.type === "string" ? mapClass(item.type) : null;
  if (
    !isTruthy(role) &&
    kind !== null &&
    LANGCHAIN_TYPES.has(kind) &&
    "content" in item
  ) {
    return { role: kind, content: item.content };
  }
  if (typeof role === "string") {
    const content = item.content;
    if (
      (content === null || content === undefined) &&
      Array.isArray(item.parts)
    ) {
      return { role, content: partsText(item.parts) };
    }
    return { role, content };
  }
  return null;
}

// The agent side's chat: the messages of an array, or of one held under
// `messages`. Null when it holds no message, e.g. a list of documents.
function agentChat(parsed: unknown): AgentMessage[] | null {
  const items =
    isRecord(parsed) && Array.isArray(parsed.messages)
      ? parsed.messages
      : parsed;
  if (!Array.isArray(items)) return null;
  const found: AgentMessage[] = [];
  for (const item of items) {
    const message = asMessage(item);
    if (message) found.push(message);
  }
  return found.length > 0 ? found : null;
}

// The last agent message's text, or null when the chat holds none.
function lastAgentMessage(messages: AgentMessage[]): string | null {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (AGENT_ROLES.has(messages[i].role)) {
      const content = messages[i].content;
      if (content === null || content === undefined) return "";
      return typeof content === "string" ? content : jsonText(content);
    }
  }
  return null;
}

// The text of a message's `parts`: a string `content` of a part typed "text"
// (OTel GenAI) or else a string `text` (Gemini), joined by a space. Null when
// no part yields text, or when `parts` is not a list.
function partsText(parts: unknown): string | null {
  if (!Array.isArray(parts)) return null;
  const texts: string[] = [];
  for (const part of parts) {
    if (!isRecord(part)) continue;
    // A value ingest parsed into an object or a number reads as its JSON.
    if (part.type === "text" && part.content != null) {
      texts.push(contentText(part.content));
    } else if (part.text != null) {
      texts.push(contentText(part.text));
    }
  }
  return texts.length > 0 ? texts.join(" ") : null;
}

function firstTextField(
  object: Record<string, unknown>,
  keys: string[],
): string | null {
  for (const key of keys) {
    if (typeof object[key] === "string") return object[key] as string;
  }
  return null;
}

// The user's text in a trace's input: a text field of an object, a chat's last
// user message, or the value itself.
export function userText(value: unknown): string {
  const text = asText(value);
  const parsed = parseJSON(text);
  if (parsed === undefined) return text;
  if (isRecord(parsed)) {
    const field = firstTextField(parsed, TEXT_KEYS);
    if (field !== null) return field;
  }
  const messages = chatMessages(parsed);
  if (messages) {
    const found = lastMessage(messages, USER_ROLES);
    if (found !== null) return found;
  }
  return text;
}

// A string as it is; anything else as no text, so it never names a role or
// class (the backend compares the value itself).
function textOrNone(value: unknown): string {
  return typeof value === "string" ? value : "";
}

// A value as JSON; nothing when it can't be written.
function jsonText(value: unknown): string {
  try {
    return JSON.stringify(value) ?? "";
  } catch {
    return "";
  }
}

// Part of an output as its JSON, when nothing in it reads as the reply: an
// object without its `input` or `query`.
function rawReply(node: unknown): string {
  if (!isRecord(node)) return jsonText(node);
  // fromEntries keeps an own "__proto__" key, as the backend does.
  return jsonText(
    Object.fromEntries(
      Object.entries(node).filter(([key]) => !QUESTION_KEYS.includes(key)),
    ),
  );
}

// One message object that is the whole output (it has no `messages` key): any
// object with a string `role`, or a typed or constructor object whose role is
// in MESSAGE_ROLES (not, e.g., a Document).
function singleMessage(node: unknown): AgentMessage | null {
  if (!isRecord(node) || "messages" in node) return null;
  const message = asMessage(node);
  if (message === null || MESSAGE_ROLES.has(message.role)) return message;
  return message.role && typeof node.role === "string" ? message : null;
}

// The first agent text field that ingest parsed into an object or an array.
function firstNestedField(object: Record<string, unknown>): unknown {
  for (const key of AGENT_TEXT_KEYS) {
    const value = object[key];
    if (Array.isArray(value) || isRecord(value)) return value;
  }
  return undefined;
}

// The agent's reply in a parsed output, as the backend's `_agent_reply`; null
// when nothing in it reads as one. Nested fields are read in a loop, not by
// recursion, so a deep output can't exhaust the stack.
function agentReply(parsed: unknown): string | null {
  let node = parsed;
  let nested = false;
  for (;;) {
    const single = singleMessage(node);
    const messages = single ? [single] : agentChat(node);
    if (messages) {
      const reply = lastAgentMessage(messages);
      if (reply !== null) return reply;
    }
    // A single message from anyone but the agent is not the reply.
    if (single) return "";
    if (isRecord(node)) {
      const field = firstTextField(node, AGENT_TEXT_KEYS);
      if (field !== null) return field;
      const inner = firstNestedField(node);
      if (inner !== undefined) {
        node = inner;
        nested = true;
        continue;
      }
    }
    // A chat with no agent message, and no field that reads, has no reply.
    if (messages) return "";
    return nested ? rawReply(node) : null;
  }
}

// The agent's reply in a trace's output: a chat, or one message object, gives
// its last agent message, and nothing when it holds none, since a user message
// is not the reply. An object gives one of the agent's text fields, never the
// user's (`input`, `query`), following a field that holds an object or an
// array. With no reply, an object holding the user's question shows its JSON
// without it; anything else is shown as its raw text.
export function agentText(value: unknown): string {
  if (value === null || value === undefined) return "";
  const text = asText(value);
  const parsed = parseJSON(text);
  if (parsed === undefined) return text;
  const reply = agentReply(parsed);
  if (reply !== null) return reply;
  if (
    isRecord(parsed) &&
    Object.keys(parsed).some((key) => QUESTION_KEYS.includes(key))
  ) {
    return rawReply(parsed);
  }
  return text;
}

// Media and long binary runs are replaced, never rendered as text.
export function readableText(value: string): string {
  return value
    .replace(DATA_URI, "[media]")
    .replace(BASE64_RUN, "[binary data]")
    .trim();
}

export function buildConversation(rows: SessionTraceRow[]): ConversationTurn[] {
  const turns: ConversationTurn[] = [];
  rows.forEach((row, traceIndex) => {
    const startedAt = row.system_metrics?.start_time ?? null;
    const pairs: [TurnRole, string][] = [
      ["user", readableText(userText(row.input))],
      ["agent", readableText(agentText(row.output))],
    ];
    for (const [role, text] of pairs) {
      if (!text) continue;
      turns.push({
        key: `${row.trace_id}:${role}`,
        traceId: row.trace_id,
        traceIndex,
        role,
        text,
        startedAt,
      });
    }
  });
  return turns;
}

export interface TimelineBar {
  traceId: string;
  traceIndex: number;
  // Percentages of the session's span of time, for absolute positioning.
  leftPct: number;
  widthPct: number;
  // Overlapping traces go to separate lanes; lane 0 is the top.
  lane: number;
  startedAt: string;
  // Null when the trace reports no latency; its bar is then MIN_BAR_PCT wide.
  latencyMs: number | null;
}

export interface SessionTimeline {
  bars: TimelineBar[];
  lanes: number;
  // Traces without a readable start time are left off the timeline.
  omitted: number;
}

// A bar is never narrower than this, so a fast trace stays clickable.
export const MIN_BAR_PCT = 0.6;

// A trace's latency in ms: null when the row reports none (null, missing or
// not a number), never negative.
function readLatency(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  const latency = Number(value);
  return Number.isFinite(latency) ? Math.max(0, latency) : null;
}

export function buildTimeline(rows: SessionTraceRow[]): SessionTimeline {
  const timed = rows
    .map((row, traceIndex) => {
      const startedAt = row.system_metrics?.start_time ?? null;
      const start = startedAt ? Date.parse(startedAt) : Number.NaN;
      const latencyMs = readLatency(row.system_metrics?.total_latency_ms);
      return {
        row,
        traceIndex,
        startedAt,
        start,
        latencyMs,
        latency: latencyMs ?? 0,
      };
    })
    .filter(
      (entry) => entry.startedAt !== null && Number.isFinite(entry.start),
    );
  const omitted = rows.length - timed.length;
  if (timed.length === 0) return { bars: [], lanes: 0, omitted };

  const first = Math.min(...timed.map((entry) => entry.start));
  const last = Math.max(...timed.map((entry) => entry.start + entry.latency));
  const total = Math.max(last - first, 1);

  const ordered = [...timed].sort(
    (a, b) => a.start - b.start || a.traceIndex - b.traceIndex,
  );
  // Greedy packing: each bar takes the first lane that is free when it starts.
  const laneEnds: number[] = [];
  const bars: TimelineBar[] = ordered.map((entry) => {
    // The width is clamped first and the bar then pulled left to fit, so a bar
    // at the session's end (e.g. the last trace with no latency) is never
    // squeezed to zero width.
    const widthPct = Math.min(
      100,
      Math.max((entry.latency / total) * 100, MIN_BAR_PCT),
    );
    const leftPct = Math.min(
      ((entry.start - first) / total) * 100,
      100 - widthPct,
    );
    let lane = laneEnds.findIndex((end) => end <= leftPct);
    if (lane === -1) {
      lane = laneEnds.length;
      laneEnds.push(0);
    }
    laneEnds[lane] = leftPct + widthPct;
    return {
      traceId: entry.row.trace_id,
      traceIndex: entry.traceIndex,
      leftPct,
      widthPct,
      lane,
      startedAt: entry.startedAt as string,
      latencyMs: entry.latencyMs,
    };
  });
  bars.sort((a, b) => a.traceIndex - b.traceIndex);
  return { bars, lanes: laneEnds.length, omitted };
}

export interface SearchMatch {
  turnKey: string;
  // Character offsets into the turn's text, end exclusive.
  start: number;
  end: number;
}

// Case-insensitive matches of `query` across turns, in reading order.
// Whitespace-only queries match nothing; matches never overlap.
export function searchTurns(
  turns: ConversationTurn[],
  query: string,
): SearchMatch[] {
  const needle = query.trim();
  if (!needle) return [];
  // Matching on the original text keeps offsets exact: lower-casing first can
  // change a string's length (e.g. "İ"), which would shift every offset.
  const pattern = new RegExp(
    needle.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"),
    "giu",
  );
  const matches: SearchMatch[] = [];
  for (const turn of turns) {
    for (const found of turn.text.matchAll(pattern)) {
      const start = found.index ?? 0;
      matches.push({
        turnKey: turn.key,
        start,
        end: start + found[0].length,
      });
    }
  }
  return matches;
}
