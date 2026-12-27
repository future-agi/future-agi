// A session read as one conversation: its traces' turns in order, a timeline
// of the traces, and search across the turns. Pure functions over the rows the
// session query already returns (POST /tracer/trace-session/{id}/query/).
//
// Each trace's input/output is the root span's raw text. Chat apps often send
// the whole history as the input, so the user turn is the input's LAST user
// message and the agent turn the output's LAST agent message; a trace then adds
// only its new exchange.
//
// Both sides port the backend's reader, tracer/services/instant_eval_rows.py
// (`message_text` and `agent_text`), rule for rule.
//
// The user side (`userText`, as `message_text`): an object's first string
// field among content, text, message, output, input and query; else one user
// or human message object with no `messages`, which gives its content or the
// text of its parts (never null); else a chat's last user or human message,
// read the same way; else the text as it came.
//
// The agent side (`agentText`, as `agent_text`): no output gives nothing, and
// text that is not JSON gives itself. A part of a JSON output reads as follows
// (`partReply`, as `_reply`):
// - One message object (no `messages` key) whose role is exactly an agent role
//   (assistant, ai, agent, model, bot), a LangChain type or "user". An agent
//   message gives its content, else its agent text fields; a message from
//   anyone else gives nothing. Any other role ("admin", "Researcher",
//   "Assistant") is data, and the object is read by its fields.
// - A chat (an array, or one under `messages`, holding a message) gives the
//   content of its last agent message. An array with no agent message gives
//   nothing; an object's `messages` with none fall through to its fields.
// - An object gives its first non-empty string field among content, text,
//   message, output, answer, result and response, never `input` or `query`;
//   else each such field holding an object or an array, in order, read the
//   same way, until one gives a reply.
// - An array that is not a chat gives the reply of its last item that has one.
//   A top-level array that is not a chat is read this way only on the fallback.
// When nothing reads as a reply and the output holds `input` or `query` at any
// depth, the fallback (`rawReply`, as `_raw_reply`) follows an agent field down
// while it is the only field outside `input` and `query` that holds a value,
// reads an array it ends on by its items, and else gives that part's JSON
// without `input` or `query` at any depth; nothing when no value is left.
// Which parts hold a value is worked out once per output (`holdingOf`, as
// `_holding`). Any other output is shown as written. An output that nests too
// deep to read gives its text, or nothing when it holds the question.
//
// A message is an item with a string `role`, a LangChain or LangGraph message
// with a `type` (human, ai, ..., or a class name such as AIMessageChunk) and
// `content`, or a serialised constructor object (`lc`, `kwargs`). A role
// message with no `content` reads the text of its `parts` (OTel
// `{type: "text", content}` or Gemini `{text}`), joined by a space.
//
// Where this side differs from the backend: its JSON is compact (`{"a":1}`, not
// `{"a": 1}`) and keeps non-ASCII characters, which the backend escapes in
// message, part and user content (not in the fallback's JSON); JSON.parse
// rejects NaN and Infinity, so such an output is shown as written; numbers are
// written as JavaScript reads them (1.0 as 1, large integers rounded); an
// object's integer-like keys come first in its JSON; and how deep an output
// can nest before it is too deep to read is set by the JavaScript engine, not
// by Python's limits.

import type { Exchange, Message, SessionFacts } from "./screenTypes";

export interface SessionTraceRow {
  trace_id: string;
  input?: unknown;
  output?: unknown;
  /** The sides of which only a shortened preview was sent. */
  content_unavailable?: string[] | null;
  system_metrics?: {
    start_time?: string | null;
    total_latency_ms?: number | null;
    total_cost?: number | null;
    total_tokens?: number | null;
    user_id?: string | number | null;
  } | null;
  evals_metrics?: Record<string, unknown> | null;
  tool_count?: number | null;
  failed_tool_count?: number | null;
  failed_tools?: string[] | null;
  run_failed?: boolean | null;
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
const LANGCHAIN_TYPES = new Set([
  "human",
  "ai",
  "system",
  "tool",
  "function",
  "chat",
  "developer",
]);
// The roles, matched exactly, that make an object one message; any other
// `role` is data the object holds.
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

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

// An object or an array: a part of an output that holds other parts.
type JsonNode = Record<string, unknown> | unknown[];

function isNode(value: unknown): value is JsonNode {
  return Array.isArray(value) || isRecord(value);
}

// Own keys only, so nothing on Object.prototype is read as data.
function has(object: Record<string, unknown>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(object, key);
}

// Truthiness as the backend reads it: empty strings, arrays and objects, zero,
// null and false are all false.
function isTruthy(value: unknown): boolean {
  if (Array.isArray(value)) return value.length > 0;
  if (isRecord(value)) return Object.keys(value).length > 0;
  return Boolean(value);
}

// A string as it is; anything else as no text, so it never names a role or
// class (the backend compares the value itself).
function textOrNone(value: unknown): string {
  return typeof value === "string" ? value : "";
}

// A value as JSON; nothing when it can't be written.
function jsonText(
  value: unknown,
  replacer?: (key: string, value: unknown) => unknown,
): string {
  try {
    return JSON.stringify(value, replacer) ?? "";
  } catch {
    return "";
  }
}

// A message's content as text: nothing when it is null, and its JSON when
// ingest parsed it into an object, an array or a number.
function contentText(content: unknown): string {
  if (content === null || content === undefined) return "";
  return typeof content === "string" ? content : jsonText(content);
}

// The text of a message's `parts`: a part's `content` when its type is "text"
// (OTel GenAI), else its `text` (Gemini), joined by a space. A value ingest
// parsed into an object or a number reads as its JSON. Null when no part
// yields text, or when `parts` is not a list.
function partsText(parts: unknown): string | null {
  if (!Array.isArray(parts)) return null;
  const texts: string[] = [];
  for (const part of parts) {
    if (!isRecord(part)) continue;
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

// A user message's content, or the text of its parts when it has none;
// nothing when no part holds text.
function userContent(message: Record<string, unknown>): string {
  const content = message.content;
  return content === null || content === undefined
    ? partsText(message.parts) ?? ""
    : contentText(content);
}

// The user's text in a trace's input: a text field of an object, one user
// message object, a chat's last user message, or the value itself.
export function userText(value: unknown): string {
  const text = asText(value);
  const parsed = parseJSON(text);
  if (parsed === undefined) return text;
  let items = parsed;
  if (isRecord(parsed)) {
    const field = firstTextField(parsed, TEXT_KEYS);
    if (field !== null) return field;
    const messages = parsed.messages;
    if (
      USER_ROLES.has(textOrNone(parsed.role)) &&
      (messages === null || messages === undefined)
    ) {
      return userContent(parsed);
    }
    items = Array.isArray(messages) ? messages : parsed;
  }
  if (Array.isArray(items)) {
    for (let i = items.length - 1; i >= 0; i -= 1) {
      const message: unknown = items[i];
      if (isRecord(message) && USER_ROLES.has(textOrNone(message.role))) {
        return userContent(message);
      }
    }
  }
  return text;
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
// `role`, or a LangChain message whose `type` is its role. A role message
// with no content reads the text of its parts, and null when none has text.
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
      : LANGCHAIN_CLASSES.get(name) ?? "";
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
    has(item, "content")
  ) {
    return { role: kind, content: item.content };
  }
  if (typeof role === "string") {
    return { role, content: item.content ?? partsText(item.parts) };
  }
  return null;
}

// A chat's messages: those of an array, or of one held under `messages`. Null
// when it holds no message, e.g. a list of documents or content parts.
function agentChat(node: unknown): AgentMessage[] | null {
  const items = isRecord(node) ? node.messages : node;
  if (!Array.isArray(items)) return null;
  const found: AgentMessage[] = [];
  for (const item of items) {
    const message = asMessage(item);
    if (message) found.push(message);
  }
  return found.length > 0 ? found : null;
}

// An object's role and content when it is one message (no `messages` key)
// whose role is exactly one of MESSAGE_ROLES. Null for any other object, which
// is then read by its fields: one whose `role` is other data ("admin",
// "Researcher", "User" in a record) or a Document.
function singleMessage(node: Record<string, unknown>): AgentMessage | null {
  if (has(node, "messages")) return null;
  const message = asMessage(node);
  return message !== null && MESSAGE_ROLES.has(message.role) ? message : null;
}

// The agent's reply in part of an output, as the backend's `_reply`: its text;
// nothing when what it holds is settled as no reply (a message from someone
// else, or a chat with no agent message); null when nothing in it reads as one.
function partReply(node: unknown): string | null {
  if (isRecord(node)) {
    const single = singleMessage(node);
    if (single !== null) {
      if (!AGENT_ROLES.has(single.role)) return "";
      return contentText(single.content) || fieldsReply(node) || "";
    }
  }
  const messages = agentChat(node);
  if (messages !== null) {
    for (let i = messages.length - 1; i >= 0; i -= 1) {
      if (AGENT_ROLES.has(messages[i].role)) {
        return contentText(messages[i].content);
      }
    }
  }
  if (isRecord(node)) {
    const found = fieldsReply(node);
    return found === null && messages !== null ? "" : found;
  }
  if (Array.isArray(node)) return messages !== null ? "" : itemsReply(node);
  return null;
}

// An object's reply among its agent text fields, never `input` or `query`: its
// first string field that holds text, else the first field holding an object
// or an array that reads as a reply. Nothing when an empty string field or a
// settled field is all there is; null when no field reads.
function fieldsReply(node: Record<string, unknown>): string | null {
  const fields = AGENT_TEXT_KEYS.map((key) => node[key]);
  let settled = false;
  for (const field of fields) {
    if (typeof field === "string") {
      if (field) return field;
      settled = true;
    }
  }
  for (const field of fields) {
    if (isNode(field)) {
      const found = partReply(field);
      if (found) return found;
      settled = settled || found !== null;
    }
  }
  return settled ? "" : null;
}

// The reply of the last item of an array that is not a chat whose reply holds
// text, reading objects and arrays only. Nothing when an item is settled as no
// reply and none reads; null when no item reads.
function itemsReply(items: unknown[]): string | null {
  let settled = false;
  for (let i = items.length - 1; i >= 0; i -= 1) {
    const item: unknown = items[i];
    if (isNode(item)) {
      const found = partReply(item);
      if (found) return found;
      settled = settled || found !== null;
    }
  }
  return settled ? "" : null;
}

// The agent's reply in a parsed output, as the backend's `_agent_reply`; null
// when nothing in it reads as one. A top-level array that is not a chat gives
// null: its items are read only when it holds the user's question.
function agentReply(parsed: JsonNode): string | null {
  if (Array.isArray(parsed) && agentChat(parsed) === null) return null;
  return partReply(parsed);
}

// Whether each object and array of an output holds a value outside `input`
// and `query`, keyed by the part itself.
type Holding = Map<JsonNode, boolean>;

// Whether a value holds something other than null or an empty string outside
// `input` and `query`: an object or an array as `holding` records it, without
// walking it again.
function held(value: unknown, holding: Holding): boolean {
  if (isNode(value)) return holding.get(value) ?? false;
  return value !== null && value !== undefined && value !== "";
}

// A part's children, leaving out an object's `input` and `query`.
function childrenOf(node: JsonNode): unknown[] {
  if (Array.isArray(node)) return node;
  return Object.entries(node)
    .filter(([key]) => !QUESTION_KEYS.includes(key))
    .map(([, value]) => value);
}

// `held` for every object and array in an output, as the backend's
// `_holding`: one pass with a stack, children before their parent.
function holdingOf(root: JsonNode): Holding {
  const holding: Holding = new Map();
  const stack: [JsonNode, boolean][] = [[root, false]];
  while (stack.length > 0) {
    const [node, childrenDone] = stack.pop() as [JsonNode, boolean];
    const children = childrenOf(node);
    if (!childrenDone) {
      stack.push([node, true]);
      for (const child of children) {
        if (isNode(child)) stack.push([child, false]);
      }
      continue;
    }
    holding.set(
      node,
      children.some((child) => held(child, holding)),
    );
  }
  return holding;
}

// An object's only field outside `input` and `query` that holds a value, when
// it is an agent text field holding an object or an array; null otherwise, and
// when more than one field holds a value. Reads only the object's own fields.
function innerField(node: JsonNode, holding: Holding): JsonNode | null {
  if (!isRecord(node)) return null;
  let found: string | null = null;
  for (const [key, value] of Object.entries(node)) {
    if (QUESTION_KEYS.includes(key) || !held(value, holding)) continue;
    if (found !== null) return null;
    found = key;
  }
  if (found === null || !AGENT_TEXT_KEYS.includes(found)) return null;
  const field = node[found];
  return isNode(field) ? field : null;
}

// Whether an output holds `input` or `query` at any depth; walked with a
// stack, not by recursion, so a deep output can't exhaust it.
function asks(root: unknown): boolean {
  const stack: unknown[] = [root];
  while (stack.length > 0) {
    const item = stack.pop();
    if (Array.isArray(item)) {
      for (const child of item) stack.push(child);
    } else if (isRecord(item)) {
      if (QUESTION_KEYS.some((key) => has(item, key))) return true;
      for (const child of Object.values(item)) stack.push(child);
    }
  }
  return false;
}

// Leaves `input` and `query` out of the JSON at every depth. An array's keys
// are its indices, so only an object's fields are ever left out.
function withoutQuestion(key: string, value: unknown): unknown {
  return QUESTION_KEYS.includes(key) ? undefined : value;
}

// The JSON of an output that holds the user's question, when nothing in it
// reads as the reply, as the backend's `_raw_reply`. An agent field holding an
// object or an array is followed down while it is the only field that holds a
// value, so no sibling is dropped; an array it ends on gives its items' reply
// first. Nothing when no value is left.
function rawReply(root: JsonNode): string {
  // Worked out once for the whole output, so following the fields down costs
  // one pass, not one walk per level.
  const holding = holdingOf(root);
  let node = root;
  let inner = innerField(node, holding);
  while (inner !== null) {
    node = inner;
    inner = innerField(node, holding);
  }
  if (Array.isArray(node)) {
    const found = itemsReply(node);
    if (found !== null) return found;
  }
  if (!holding.get(node)) return "";
  return jsonText(node, withoutQuestion);
}

// The agent's reply in a trace's output: a chat, or one message object, gives
// its last agent message, and nothing when it holds none, since a user message
// is not the reply. An object gives one of the agent's text fields, never the
// user's (`input`, `query`). With no reply, an output holding the user's
// question at any depth shows its JSON without it; anything else is shown as
// its raw text.
export function agentText(value: unknown): string {
  if (value === null || value === undefined) return "";
  const text = asText(value);
  const parsed = parseJSON(text);
  if (!isNode(parsed)) return text;
  try {
    const found = agentReply(parsed);
    if (found === null && asks(parsed)) return rawReply(parsed);
    return found ?? text;
  } catch {
    // Too deep to read: its raw text, never the user's question.
    return asks(parsed) ? "" : text;
  }
}

// Media and long binary runs are replaced, never rendered as text.
export function readableText(value: string): string {
  return value
    .replace(DATA_URI, "[media]")
    .replace(BASE64_RUN, "[binary data]")
    .trim();
}

const TEXT_PARTS = new Set(["text", "input_text", "output_text"]);
// A part that is a picture or a sound, by its type or by its MIME type, also
// where it was written into a string.
const IMAGE_PART =
  /\\?"(?:type\\?"\s*:\s*\\?"(?:image_url|input_image|image)|mime_?[tT]ype\\?"\s*:\s*\\?"image\/)/;
const AUDIO_PART =
  /\\?"(?:type\\?"\s*:\s*\\?"(?:input_audio|audio)|mime_?[tT]ype\\?"\s*:\s*\\?"audio\/)/;

// The content parts of a chat message as text, as the backend's `_parts_text`
// (ee/agenthub/insights/units.py): the words of its text parts, and "[image]"
// or "[audio]" for the others. Null when the text is no list of parts, or
// holds one that is none of these: it is then shown as it was written.
export function contentPartsText(text: string): string | null {
  if (text.trimStart()[0] !== "[") return null;
  const parts = parseJSON(text);
  if (!Array.isArray(parts) || parts.length === 0) return null;
  const out: string[] = [];
  for (const part of parts) {
    if (!isRecord(part)) return null;
    if (
      TEXT_PARTS.has(textOrNone(part.type)) &&
      typeof part.text === "string"
    ) {
      out.push(part.text);
      continue;
    }
    const written = jsonText(part);
    if (IMAGE_PART.test(written)) out.push("[image]");
    else if (AUDIO_PART.test(written)) out.push("[audio]");
    else return null;
  }
  return out.join(" ");
}

// One side of a trace as people read it.
function sideText(text: string): string {
  return readableText(contentPartsText(text) || text);
}

export function buildConversation(rows: SessionTraceRow[]): ConversationTurn[] {
  const turns: ConversationTurn[] = [];
  rows.forEach((row, traceIndex) => {
    const startedAt = row.system_metrics?.start_time ?? null;
    const pairs: [TurnRole, string][] = [
      ["user", sideText(userText(row.input))],
      ["agent", sideText(agentText(row.output))],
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

// ---- A row as one turn of the conversation (screenTypes' Exchange) ----

const CALL_INPUT = /^\s*\{\s*"transcript"\s*:\s*\[/;
const CALL_ROLES: Record<string, Message["role"]> = {
  user: "user",
  agent: "agent",
  assistant: "agent",
};

const listOf = (value: unknown): Record<string, unknown>[] =>
  Array.isArray(value) ? value.filter(isRecord) : [];
const spoken = (value: unknown): string =>
  readableText(value === null || value === undefined ? "" : String(value))
    .split(/\s+/)
    .join(" ");

// A recorded call as an import sends it (ElevenLabs, Bland): all of it as the
// trace's input, in JSON, and no output. Rule for rule the backend's
// `_recorded_call` and `_call_steps`: null for any other trace, one that was
// given a transcript to work on included, for that one has an output, and one
// whose messages keep their words under another name.
export function recordedCall(
  input: unknown,
  output: unknown,
): Message[] | null {
  const written = asText(input);
  if (!CALL_INPUT.test(written)) return null;
  if (/[\p{L}\p{N}_]/u.test(asText(output))) return null;
  const sent = parseJSON(written);
  if (!isRecord(sent) || Object.keys(sent).join() !== "transcript") return null;
  const said = sent.transcript;
  if (!Array.isArray(said) || said.length === 0) return null;
  const held = said.every(
    (one) =>
      isRecord(one) &&
      has(one, "role") &&
      (has(one, "message") ||
        isTruthy(one.tool_calls) ||
        isTruthy(one.tool_results)),
  );
  if (!held) return null;
  const lines = said as Record<string, unknown>[];
  // What a tool returned may come with a later message.
  const returned = new Map(
    lines
      .flatMap((one) => listOf(one.tool_results))
      .map((result) => [String(result.request_id), result]),
  );
  return lines.flatMap((one) => {
    const role = CALL_ROLES[String(one.role).toLowerCase()] ?? "other";
    const text = spoken(one.message);
    const tools = listOf(one.tool_calls).map((made): Message => {
      const result = returned.get(String(made.request_id));
      const name = spoken(made.tool_name) || "tool";
      const failed = isTruthy(result?.is_error);
      const got = asText(result?.result_value);
      const error = failed ? asText(result?.raw_error_message) : "";
      return {
        role: "tool",
        text: got || error,
        tool: {
          name,
          kind: "tool",
          failed,
          input: asText(made.params_as_json),
          result: got,
          error,
        },
      };
    });
    return [...(text ? [{ role, text }] : []), ...tools];
  });
}

function readNumber(value: unknown): number | null {
  if (typeof value === "string" && value.trim() === "") return null;
  if (typeof value !== "number" && typeof value !== "string") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}
// The backend sends 0 for a cost, a count or a length nobody recorded.
const recorded = (value: unknown): number | null => {
  const number = readNumber(value);
  return number !== null && number > 0 ? number : null;
};

/** What the session query, or a row of the list of sessions, says of a session
 * as a whole. The two call the number of its traces differently. */
export interface SessionSummary {
  start_time?: string | null;
  /** In seconds. */
  duration?: number | null;
  total_cost?: number | null;
  total_tokens?: number | null;
  total_traces?: number | null;
  total_traces_count?: number | null;
  user_id?: string | null;
}

/** Its facts: what was not recorded is null. */
export function factsOf(
  summary: SessionSummary | null | undefined,
  observed = false,
): SessionFacts | null {
  if (!summary) return null;
  const seconds = recorded(summary.duration);
  return {
    startedAt: summary.start_time ?? null,
    durationMs: seconds === null ? null : seconds * 1000,
    traces: recorded(summary.total_traces ?? summary.total_traces_count),
    cost: recorded(summary.total_cost),
    tokens: recorded(summary.total_tokens),
    userId: summary.user_id || null,
    observed,
  };
}

// One eval's result in a word. The session query sends `score` as a 0-100
// number (a yes or no arrives as a pass rate), or null with `error: true` or a
// lifecycle `status`; other reads send "Passed", "Failed" or a choice.
function evalResult(metric: Record<string, unknown>): string {
  if (metric.error === true) return "Error";
  const { score } = metric;
  if (typeof score === "boolean") return score ? "Pass" : "Fail";
  const number = readNumber(score);
  if (number !== null) return `${Number(number.toFixed(2))}%`;
  if (typeof score === "string" && score.trim()) return score.trim();
  if (Array.isArray(score) && score.length > 0) {
    return score.map(String).join(", ");
  }
  const choices = isRecord(score) ? score.choices ?? score.choice : null;
  if (Array.isArray(choices) && choices.length > 0) {
    return choices.map(String).join(", ");
  }
  if (typeof choices === "string" && choices.trim()) return choices.trim();
  const status = textOrNone(metric.status);
  return status ? status.charAt(0).toUpperCase() + status.slice(1) : "No score";
}

const SIDES = ["input", "output"] as const;

/** A row of the session query as one turn, `index` its place in the session.
 * What the server did not send is null, never 0 and never "none". */
export function exchangeOf(row: SessionTraceRow, index: number): Exchange {
  const metrics = row.system_metrics ?? {};
  const user = metrics.user_id;
  const call = recordedCall(row.input, row.output);
  const messages: Message[] =
    call ??
    buildConversation([row]).map(({ role, text }): Message => ({ role, text }));
  const calls = call?.filter((message) => message.tool);
  const failed = calls?.filter((message) => message.tool?.failed);
  return {
    traceId: row.trace_id,
    index,
    startedAt: metrics.start_time ?? null,
    latencyMs: recorded(metrics.total_latency_ms),
    cost: recorded(metrics.total_cost),
    tokens: recorded(metrics.total_tokens),
    userId: user === null || user === undefined ? null : String(user) || null,
    evals: Object.entries(row.evals_metrics ?? {}).flatMap(([key, metric]) =>
      isRecord(metric)
        ? [
            {
              name: textOrNone(metric.name).trim() || key,
              result: evalResult(metric),
            },
          ]
        : [],
    ),
    unavailable: SIDES.filter((side) =>
      row.content_unavailable?.includes(side),
    ),
    toolCount: calls?.length || (row.tool_count ?? null),
    failedToolCount: calls?.length
      ? failed?.length ?? 0
      : row.failed_tool_count ?? null,
    failedTools: failed?.length
      ? [...new Set(failed.map((message) => message.tool?.name ?? ""))].slice(
          0,
          3,
        )
      : row.failed_tools ?? [],
    failure: row.run_failed ? "" : null,
    messages,
  };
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

/** `whole`: when the session began and ended, as far as that is known. With
 * it a trace keeps its place while others are still on their way. */
export function buildTimeline(
  rows: Pick<SessionTraceRow, "trace_id" | "system_metrics">[],
  whole: { start: number; end: number } | null = null,
): SessionTimeline {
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

  const first = Math.min(
    ...timed.map((entry) => entry.start),
    whole?.start ?? Infinity,
  );
  const last = Math.max(
    ...timed.map((entry) => entry.start + entry.latency),
    whole?.end ?? -Infinity,
  );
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
