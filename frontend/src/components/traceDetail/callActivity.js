import { enrichTurns } from "../VoiceDetailDrawerV2/transcriptUtils";

// Upper bounds: the drawer never walks, or renders, an unbounded tree.
const MAX_SPANS = 5000;
export const MAX_ACTIVITY = 200;

// A full ISO date and time, with an optional zone. Looser text ("12/31", a
// date alone) does not state an instant, whatever Date.parse makes of it.
const ISO_TIME =
  /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}(:?\d{2})?)?$/i;
const HAS_ZONE = /(Z|[+-]\d{2}(:?\d{2})?)$/i;

/**
 * Milliseconds since the epoch for an ISO time string, or null. Times from
 * ClickHouse are UTC and the API can drop the zone, so a zone-less time is
 * read as UTC.
 */
export function utcMs(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  if (!ISO_TIME.test(trimmed)) return null;
  const iso = trimmed.replace(" ", "T");
  const ms = Date.parse(HAS_ZONE.test(iso) ? iso : `${iso}Z`);
  return Number.isFinite(ms) ? ms : null;
}

// Keys a transcript row may state its time under, in the order read.
const TIME_KEYS = [
  "timestamp",
  "timeStamp",
  "time",
  "start_time",
  "startTime",
  "start",
  "startTimeSeconds",
  "start_time_seconds",
];
const NUMERIC_TEXT = /^\s*-?\d+(\.\d+)?\s*$/;

/**
 * A transcript row's wall-clock time in milliseconds, only when the row
 * states one: an ISO time, or an epoch value in seconds or milliseconds.
 * Seconds counted from the start of the call are not wall clock, so they
 * give null.
 */
export function turnWallMs(turn) {
  for (const key of TIME_KEYS) {
    const value = turn?.[key];
    if (typeof value === "string" && !NUMERIC_TEXT.test(value)) {
      const ms = utcMs(value);
      if (ms !== null) return ms;
      continue;
    }
    const n = typeof value === "string" ? Number(value) : value;
    if (typeof n !== "number" || !Number.isFinite(n)) continue;
    // Epoch milliseconds, then epoch seconds; anything smaller is relative.
    if (n >= 1e12) return n;
    if (n >= 1e9) return n * 1000;
  }
  return null;
}

// Roles that are not speech: a tool never sits between these, timed or not.
const NOT_SPEECH = new Set(["system", "tool", "world_actor"]);
const isSpeech = (role) => !NOT_SPEECH.has(role);

const isRow = (row) => !!row && typeof row === "object";

/**
 * The transcript with a stable id on every row, so activity can anchor to
 * the turn the view renders. Ids already present are kept, and a generated
 * id never repeats one of them. Only rows that gain an id are copied.
 */
export function withTurnIds(transcript) {
  const rows = Array.isArray(transcript) ? transcript : [];
  const used = new Set();
  for (const row of rows) {
    if (isRow(row) && row.id != null) used.add(String(row.id));
  }
  return rows.map((row, index) => {
    if (!isRow(row) || row.id != null) return row;
    let id = `call-turn-${index}`;
    for (let n = 1; used.has(id); n += 1) id = `call-turn-${index}-${n}`;
    used.add(id);
    return { ...row, id };
  });
}

// Depth-first walk over a span tree, visiting at most MAX_SPANS entries.
function walk(entries, visit) {
  const pending = Array.isArray(entries) ? [...entries] : [];
  let visited = 0;
  while (pending.length && visited < MAX_SPANS) {
    visited += 1;
    const entry = pending.pop();
    if (visit(entry)) return;
    if (Array.isArray(entry?.children)) pending.push(...entry.children);
  }
}

function findEntry(tree, id) {
  let found = null;
  walk(tree, (entry) => {
    if (entry?.observation_span?.id !== id) return false;
    found = entry;
    return true;
  });
  return found;
}

// Every span below the root, not the root itself.
function spansUnder(root) {
  const spans = [];
  walk(root?.children, (entry) => {
    if (entry?.observation_span) spans.push(entry.observation_span);
    return false;
  });
  return spans;
}

const nonEmpty = (value) =>
  typeof value === "string" && value.trim() ? value.trim() : null;

const attributesOf = (span) =>
  span.span_attributes && typeof span.span_attributes === "object"
    ? span.span_attributes
    : {};

// A tool call: a span typed as a tool, or LiveKit's function-tool span,
// which names the tool it ran even when nothing typed the span.
const isToolSpan = (span) =>
  span.id != null &&
  (String(span.observation_type || "").toLowerCase() === "tool" ||
    nonEmpty(attributesOf(span)["lk.function_tool.name"]) !== null);

// What a row keeps of a tool span: its identity, kind and measured timing.
// The span's input, output, arguments and results never leave it.
function toolRow(span, callStart) {
  const attrs = attributesOf(span);
  const start = utcMs(span.start_time);
  const end = utcMs(span.end_time);
  return {
    key: String(span.id),
    spanId: String(span.id),
    name:
      nonEmpty(attrs["gen_ai.tool.name"]) ||
      nonEmpty(attrs["lk.function_tool.name"]) ||
      nonEmpty(attrs["tool.name"]) ||
      nonEmpty(attrs["tool_call.function.name"]) ||
      nonEmpty(span.name) ||
      "Unnamed tool",
    // MCP only when the span itself carries MCP protocol attributes.
    mcp: Object.keys(attrs).some((key) => key.startsWith("mcp.")),
    failed:
      String(span.status || "").toUpperCase() === "ERROR" ||
      attrs["lk.function_tool.is_error"] === true,
    wallMs: start,
    startMs: start === null ? null : start - callStart,
    // A finish only from a recorded end at or after the start: a latency of
    // zero with no end is not a measured duration.
    endMs:
      start !== null && end !== null && end >= start ? end - callStart : null,
  };
}

const byStartThenKey = (a, b) => {
  const delta = (a.startMs ?? Infinity) - (b.startMs ?? Infinity);
  if (delta) return delta;
  if (a.key < b.key) return -1;
  return a.key > b.key ? 1 : 0;
};

/**
 * The speech turns in the order the transcript view shows them, each with
 * its stated wall-clock time. Null when they cannot all be placed on that
 * clock: some turn states none, or the shown order runs against it.
 */
function speechTimeline(rows) {
  // The rows, and the ordering, the Conversation transcript renders.
  const shown = rows.filter(
    (row) => isRow(row) && row.speaker_role !== "system",
  );
  const wallById = new Map(
    shown.map((row) => [String(row.id), turnWallMs(row)]),
  );
  const speech = enrichTurns(shown)
    .filter((turn) => isSpeech(turn.role))
    .map((turn) => ({
      id: String(turn.id),
      wall: wallById.get(String(turn.id)),
    }));
  if (!speech.length) return null;
  for (let i = 0; i < speech.length; i += 1) {
    if (speech[i].wall == null) return null;
    if (i > 0 && speech[i].wall < speech[i - 1].wall) return null;
  }
  return speech;
}

/**
 * The background tool activity of one call, for the Conversation view.
 *
 * Tools come only from the subtree of the root the call detail chose, so
 * another call's tools never appear next to this call's speech. A row goes
 * between utterances only when every utterance states a wall-clock time (the
 * clock span times use) in the order the view shows them; otherwise the rows
 * form a group of their own, timed from the start of the call. No row claims
 * a position in the recording.
 *
 * Returns the transcript with a stable id on every row, so rows can anchor
 * to it, and the activity list. Neither input is mutated.
 */
export function buildCallActivity({ tree, rootSpanId, transcript }) {
  const rows = withTurnIds(transcript);
  const root = rootSpanId ? findEntry(tree, rootSpanId) : null;
  const callStart = utcMs(root?.observation_span?.start_time);
  if (!root || callStart === null) return { transcript: rows, activity: [] };

  const tools = spansUnder(root)
    .filter(isToolSpan)
    .map((span) => toolRow(span, callStart))
    .sort(byStartThenKey)
    .slice(0, MAX_ACTIVITY);

  const speech = tools.length ? speechTimeline(rows) : null;
  const activity = tools.map(({ wallMs, ...row }) => {
    if (!speech || wallMs === null) return { ...row, interleaved: false };
    // Before the first utterance that starts after the tool, so speech comes
    // first when the two start together.
    const next = speech.find((turn) => turn.wall > wallMs);
    return { ...row, interleaved: true, anchorTurnId: next ? next.id : null };
  });
  return { transcript: rows, activity };
}
