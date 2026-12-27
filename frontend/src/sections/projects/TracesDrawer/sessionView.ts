import type { ToolCall } from "./screenTypes";

// What stands beside the pure model in sessionModel.ts: how many traces the
// screen holds, and a trace's tool calls read from its trace detail.

// Loading stops once this many traces are here.
export const MAX_LOADED_TRACES = 200;

// The parts of GET /tracer/trace/{id}/ (useGetTraceDetail's `data`) read here.
// `observation_spans` is a tree of `{ observation_span, children }` nodes; a
// span's input/output is parsed JSON when it was a JSON string, else raw text.
export interface TraceDetailSpan {
  id?: string | null;
  name?: string | null;
  observation_type?: string | null;
  start_time?: string | null;
  input?: unknown;
  output?: unknown;
  status?: string | null;
  status_message?: string | null;
}

const isTool = (span: TraceDetailSpan) => span.observation_type === "tool";
const hasFailed = (span: TraceDetailSpan) =>
  String(span.status ?? "").toUpperCase() === "ERROR";

export interface TraceDetailEntry {
  observation_span?: TraceDetailSpan | null;
  children?: TraceDetailEntry[] | null;
}

export interface TraceDetailResult {
  observation_spans?: TraceDetailEntry[] | null;
}

// One tool call as it was sent; `result` is null where nothing was returned.
export interface SessionToolCall {
  spanId: string;
  name: string;
  arguments: string | object;
  result: string | object | null;
}

function toolArguments(value: unknown): string | object {
  if (value === null || value === undefined) return "";
  if (typeof value === "string" || typeof value === "object") return value;
  return String(value);
}

// No output means no result: null, undefined, "" and whitespace-only strings
// all map to null. Other strings pass through unchanged.
function toolResult(value: unknown): string | object | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "string") return value.trim() === "" ? null : value;
  if (typeof value === "object") return value;
  return String(value);
}

// The trace's tool spans, ordered by start time. Spans without a readable
// start time follow the timed ones, in tree order.
export function toolCallsOf(
  detail: TraceDetailResult | null | undefined,
): SessionToolCall[] {
  const roots = detail?.observation_spans;
  if (!Array.isArray(roots) || roots.length === 0) return [];

  // Depth-first, pre-order, in document order, with an explicit stack so a
  // deep tree cannot overflow the call stack.
  const tools: TraceDetailSpan[] = [];
  const stack: TraceDetailEntry[] = [];
  for (let i = roots.length - 1; i >= 0; i -= 1) stack.push(roots[i]);
  while (stack.length > 0) {
    const entry = stack.pop();
    if (!entry || typeof entry !== "object") continue;
    const span = entry.observation_span;
    if (span && isTool(span)) tools.push(span);
    const children = entry.children;
    if (Array.isArray(children)) {
      for (let i = children.length - 1; i >= 0; i -= 1) stack.push(children[i]);
    }
  }

  const decorated = tools.map((span, index) => {
    const start = span.start_time ? Date.parse(span.start_time) : Number.NaN;
    return { span, index, start, timed: Number.isFinite(start) };
  });
  decorated.sort((a, b) => {
    if (a.timed && b.timed) return a.start - b.start || a.index - b.index;
    if (a.timed !== b.timed) return a.timed ? -1 : 1;
    return a.index - b.index;
  });

  return decorated.map(({ span, index }) => ({
    spanId: span.id ?? `${index}`,
    name:
      typeof span.name === "string" && span.name.length > 0
        ? span.name
        : "tool",
    arguments: toolArguments(span.input),
    result: toolResult(span.output),
  }));
}

const written = (value: string | object | null): string => {
  if (value === null) return "";
  return typeof value === "string" ? value : JSON.stringify(value);
};

/** The trace's tool calls as a turn draws them, and what became of its run or
 * of a step of the agent itself where that failed. */
export function callsOf(
  detail: TraceDetailResult | null | undefined,
): ToolCall[] {
  const spans = new Map<string, TraceDetailSpan>();
  const steps: ToolCall[] = [];
  const stack = [...(detail?.observation_spans ?? [])].reverse();
  const roots = new Set(detail?.observation_spans ?? []);
  while (stack.length > 0) {
    const entry = stack.pop();
    if (!entry) continue;
    const span = entry.observation_span;
    if (span?.id) spans.set(span.id, span);
    if (span && roots.has(entry) && hasFailed(span) && !isTool(span)) {
      steps.push({
        name: "",
        kind: "step",
        failed: true,
        input: "",
        result: "",
        error: span.status_message ?? "",
      });
    }
    stack.push(...[...(entry.children ?? [])].reverse());
  }
  const calls = toolCallsOf(detail).map((call): ToolCall => {
    const span = spans.get(call.spanId);
    return {
      name: call.name,
      kind: "tool",
      failed: Boolean(span && hasFailed(span)),
      input: written(call.arguments),
      result: written(call.result),
      error: (span && hasFailed(span) && span.status_message) || "",
    };
  });
  return [...calls, ...steps];
}

// A search match inside one turn's text: character offsets (end exclusive)
// and the match's index across the whole session.
export interface HighlightRange {
  start: number;
  end: number;
  index: number;
}
