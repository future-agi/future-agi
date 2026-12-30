import { findOpaque, getSQLCompletions, tokenize } from "./sqlCompletions";
import {
  ATQL_COMMANDS,
  ATQL_FUNCTIONS,
  ATQL_PREDICATES,
  CLUSTER_TARGETS,
  TRAJECTORY_KINDS,
  TRAJECTORY_STATUSES,
} from "./atqlLanguage";

// Editing assistance on top of the SQL provider: ATQL adds predicates and
// functions to a SELECT, a few standalone commands, and trajectory patterns.
// The server compiler still owns what is valid.
const asSnippet =
  (kind, detail) =>
  ({ label, snippet, description }) => ({
    label,
    insertText: snippet,
    snippet: true,
    kind,
    detail,
    documentation: description,
  });
const PREDICATES = ATQL_PREDICATES.map(asSnippet("Keyword", "ATQL predicate"));
const FUNCTIONS = ATQL_FUNCTIONS.map(asSnippet("Function", "ATQL function"));
const COMMANDS = ATQL_COMMANDS.map(asSnippet("Keyword", "ATQL command"));

const part = (label, insertText = label) => ({
  label,
  insertText,
  snippet: insertText !== label,
  kind: "Keyword",
  detail: "ATQL command",
});
const TOP = { ...part("TOP", "TOP ${1:20}"), detail: "Closest spans to keep" };

const CLUSTER_DATASETS = {
  TRACES: "traces",
  USERS: "users",
  SESSIONS: "sessions",
};

const word = (token) =>
  token?.kind === "word" ? token.value.toUpperCase() : "";

function matching(code, from, cursor, to, items) {
  const prefix = code.slice(from, cursor).toLowerCase();
  return {
    from,
    to,
    suggestions: items
      .filter((item) => item.label.toLowerCase().startsWith(prefix))
      .map((item, index) => ({
        ...item,
        filterText: item.label,
        sortText: String(index).padStart(4, "0"),
      })),
  };
}

// Inside TRAJECTORY '…', a step is a span kind and its parentheses hold a name
// or status, for example TOOL(search, ERROR).
function patternCompletions(code, literal, cursor) {
  const written = code.slice(literal.start + 1, cursor);
  const from = cursor - written.match(/[a-z_]*$/i)[0].length;
  const inStep = /\([^)]*$/.test(written);
  const items = (inStep ? TRAJECTORY_STATUSES : TRAJECTORY_KINDS).map(
    (label) => ({
      label,
      insertText: label,
      kind: "Keyword",
      detail: inStep ? "Span status" : "Span kind",
    }),
  );
  return matching(code, from, cursor, cursor, items);
}

// What may follow the parts of a standalone command already typed.
function nextCommandParts(before) {
  switch (word(before[0])) {
    case "SHOW":
      return before.length === 1 ? [part("TREE", "TREE '${1:trace_id}'")] : [];
    case "DIFF":
      if (before.length === 1)
        return [
          part("TRAJECTORIES", "TRAJECTORIES '${1:trace_a}' VS '${2:trace_b}'"),
        ];
      return before.length === 3 ? [part("VS", "VS '${1:trace_b}'")] : [];
    case "ANALYZE":
      return before.length === 1
        ? [part("VOICE", "VOICE '${1:session_id}'")]
        : [];
    case "CLUSTER":
      if (before.length === 1)
        return CLUSTER_TARGETS.map((target) => part(target));
      if (before.length === 2) return [part("K", "K = ${1:5}")];
      return before.length === 5 ? [part("WHERE")] : [];
    default:
      return null;
  }
}

// CLUSTER … WHERE filters one dataset, so complete it as that dataset's WHERE.
function clusterFilterCompletions(code, cursor, before, datasets) {
  const where = before.find((token) => word(token) === "WHERE");
  if (word(before[0]) !== "CLUSTER" || !where) return null;
  const head = `SELECT 1 FROM ${CLUSTER_DATASETS[word(before[1])] ?? "spans"} `;
  const shift = where.start - head.length;
  const result = getSQLCompletions(
    head + code.slice(where.start),
    cursor - shift,
    datasets,
  );
  return { ...result, from: result.from + shift, to: result.to + shift };
}

export function getATQLCompletions(code, offset, datasets = []) {
  const cursor = Math.max(0, Math.min(offset, code.length));
  const tokens = tokenize(code);
  const live = tokens.filter((token) => token.kind !== "comment");
  const opaque = findOpaque(tokens, code, cursor);
  if (opaque) {
    const owner = live[live.indexOf(opaque) - 1];
    return opaque.kind === "string" && word(owner) === "TRAJECTORY"
      ? patternCompletions(code, opaque, cursor)
      : { from: cursor, to: cursor, suggestions: [] };
  }
  const active = live.find(
    (token) =>
      token.kind === "word" && cursor > token.start && cursor <= token.end,
  );
  const from = active?.start ?? cursor;
  const typed = live.filter((token) => token.end <= from);
  const before = typed.slice(
    typed.findLastIndex(
      (token) => token.kind === "symbol" && token.value === ";",
    ) + 1,
  );
  const filter = clusterFilterCompletions(code, cursor, before, datasets);
  if (filter) return filter;
  const parts = nextCommandParts(before);
  if (parts) return matching(code, from, cursor, active?.end ?? cursor, parts);
  return getSQLCompletions(code, offset, datasets, (clause) => {
    if (!before.length) return COMMANDS;
    if (before.at(-1).kind === "string" && word(before.at(-2)) === "SIMILAR_TO")
      return [TOP];
    return clause === "WHERE" ? [...PREDICATES, ...FUNCTIONS] : FUNCTIONS;
  });
}
