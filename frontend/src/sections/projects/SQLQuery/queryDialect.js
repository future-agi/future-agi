import { tokenize } from "./sqlCompletions";

// The wire values of `dialect` on runs, estimates, saved queries and history.
export const DIALECTS = [
  { value: "sql", label: "SQL" },
  { value: "atql", label: "ATQL" },
];

// Queries stored before the switcher existed carry no dialect; they are SQL.
export const normalizeDialect = (value) => (value === "atql" ? "atql" : "sql");

export const dialectLabel = (value) =>
  normalizeDialect(value) === "atql" ? "ATQL" : "SQL";

const STANDALONE_COMMANDS = new Set(["SHOW", "DIFF", "ANALYZE", "CLUSTER"]);

// SHOW TREE, DIFF TRAJECTORIES, ANALYZE VOICE and CLUSTER are whole statements,
// not SELECT queries. They have no scan estimate and the server does not accept
// them as dashboard widgets. A hint for the UI; the server compiler decides.
export function isStandaloneAtql(dialect, text) {
  if (normalizeDialect(dialect) !== "atql") return false;
  const first = tokenize(text).find((token) => token.kind !== "comment");
  return (
    first?.kind === "word" && STANDALONE_COMMANDS.has(first.value.toUpperCase())
  );
}

// SHOW TREE and DIFF TRAJECTORIES read their traces whole; CLUSTER keeps to the
// selected time window.
export function readsWholeTraces(text) {
  const first = tokenize(text).find((token) => token.kind !== "comment");
  return ["SHOW", "DIFF"].includes(first?.value.toUpperCase());
}

// Words that something must follow.
const OPEN_WORDS = new Set(
  "SELECT DISTINCT FROM JOIN ON USING WHERE AND OR NOT IN LIKE ILIKE BETWEEN IS GROUP ORDER BY HAVING LIMIT OFFSET AS WITH UNION INTERSECT EXCEPT CASE WHEN THEN ELSE OVER PARTITION INTERVAL TRAJECTORY MATCHES SIMILAR_TO TOP".split(
    " ",
  ),
);
const OPEN_SYMBOLS = new Set([..."(,.=<>!+-/%"]);

// Whether a SELECT is still being typed. The server can only refuse one, and an
// answer to every pause in typing would be an error in the browser's console.
export function isUnfinishedQuery(text) {
  const tokens = tokenize(text).filter((token) => token.kind !== "comment");
  const last = tokens.at(-1);
  const symbols = tokens.filter((token) => token.kind === "symbol");
  const count = (value) =>
    symbols.filter((token) => token.value === value).length;
  return (
    !last?.closed ||
    count("(") !== count(")") ||
    count("[") !== count("]") ||
    (last.kind === "word" && OPEN_WORDS.has(last.value.toUpperCase())) ||
    (last.kind === "symbol" && OPEN_SYMBOLS.has(last.value)) ||
    !tokens.some(
      (token) => token.kind === "word" && token.value.toUpperCase() === "FROM",
    )
  );
}

const TRACE_ID = /^[0-9a-f-]{16,64}$/i;

// Result cells and page links are data. Only a well-formed trace ID ever becomes
// query text.
export const showTreeQuery = (traceId) =>
  TRACE_ID.test(String(traceId ?? "")) ? `SHOW TREE '${traceId}'` : null;
