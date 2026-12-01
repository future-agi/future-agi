// A session read as one conversation: its traces' turns in order, a timeline
// of the traces, and search across the turns. Pure functions over the rows the
// session query already returns (POST /tracer/trace-session/{id}/query/).
//
// Each trace's input/output is the root span's raw text. Chat apps often send
// the whole history as the input, so the user turn is the input's LAST user
// message and the agent turn the output's LAST agent message; a trace then adds
// only its new exchange. These rules mirror the backend's `message_text`
// (tracer/services/instant_eval_rows.py) and `_agent_text`
// (tracer/selectors/observe_evidence.py), which Insights reads sessions with.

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
      roles.has(String((message as Record<string, unknown>).role))
    ) {
      const content = (message as Record<string, unknown>).content;
      return content === null || content === undefined
        ? ""
        : contentText(content);
    }
  }
  return null;
}

// The user's text in a trace's input: a chat array's last user message, a
// text field of an object, or the value itself.
export function userText(value: unknown): string {
  const text = asText(value);
  const parsed = parseJSON(text);
  if (parsed === undefined) return text;
  let messages: unknown = parsed;
  if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
    const object = parsed as Record<string, unknown>;
    for (const key of TEXT_KEYS) {
      if (typeof object[key] === "string") return object[key] as string;
    }
    messages = Array.isArray(object.messages) ? object.messages : parsed;
  }
  if (Array.isArray(messages)) {
    const found = lastMessage(messages, USER_ROLES);
    if (found !== null) return found;
  }
  return text;
}

// The agent's reply in a trace's output: a chat array (or an object holding one
// under `messages`) gives its last agent message, and nothing when it holds
// none, since its user message is not the reply.
export function agentText(value: unknown): string {
  const text = asText(value);
  const parsed = parseJSON(text);
  if (parsed === undefined) return text;
  let messages: unknown = parsed;
  if (
    parsed &&
    typeof parsed === "object" &&
    !Array.isArray(parsed) &&
    Array.isArray((parsed as Record<string, unknown>).messages)
  ) {
    messages = (parsed as Record<string, unknown>).messages;
  }
  if (!Array.isArray(messages)) return userText(text);
  return lastMessage(messages, AGENT_ROLES) ?? "";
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
  latencyMs: number;
}

export interface SessionTimeline {
  bars: TimelineBar[];
  lanes: number;
  // Traces without a readable start time are left off the timeline.
  omitted: number;
}

// A bar is never narrower than this, so a fast trace stays clickable.
export const MIN_BAR_PCT = 0.6;

export function buildTimeline(rows: SessionTraceRow[]): SessionTimeline {
  const timed = rows
    .map((row, traceIndex) => {
      const startedAt = row.system_metrics?.start_time ?? null;
      const start = startedAt ? Date.parse(startedAt) : Number.NaN;
      const latency = Math.max(
        0,
        Number(row.system_metrics?.total_latency_ms) || 0,
      );
      return { row, traceIndex, startedAt, start, latency };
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
    const leftPct = ((entry.start - first) / total) * 100;
    const widthPct = Math.min(
      100 - leftPct,
      Math.max((entry.latency / total) * 100, MIN_BAR_PCT),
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
      latencyMs: entry.latency,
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
