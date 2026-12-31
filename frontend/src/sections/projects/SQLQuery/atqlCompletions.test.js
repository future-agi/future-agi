import { describe, expect, it } from "vitest";
import { getATQLCompletions } from "./atqlCompletions";
import { getSQLCompletions } from "./sqlCompletions";

const datasets = [
  {
    name: "spans",
    columns: [
      { name: "trace_id", type: "String" },
      { name: "status", type: "String" },
    ],
  },
  { name: "sessions", columns: [{ name: "locale", type: "String" }] },
  { name: "derived_metrics", available: false, columns: [] },
];
const complete = (marked) =>
  getATQLCompletions(marked.replace("|", ""), marked.indexOf("|"), datasets);
const labels = (marked) =>
  complete(marked).suggestions.map((item) => item.label);
// What the editor holds after accepting the first suggestion.
const accept = (marked) => {
  const { from, to, suggestions } = complete(marked);
  const code = marked.replace("|", "");
  return code.slice(0, from) + suggestions[0].insertText + code.slice(to);
};

const COMMANDS = ["SHOW TREE", "DIFF TRAJECTORIES", "CLUSTER"];
const PREDICATES = ["TRAJECTORY", "MATCHES", "SIMILAR_TO"];

describe("ATQL completion", () => {
  it.each(["|", "SELECT 1;\n|", "-- a note\n|"])(
    "leads with the standalone commands at the start of a statement: %s",
    (marked) => {
      expect(labels(marked).slice(0, 3)).toEqual(COMMANDS);
      expect(labels(marked)).toContain("SELECT");
      // It has no data to read, so it is not offered.
      expect(labels(marked)).not.toContain("ANALYZE VOICE");
    },
  );

  it("leads a WHERE clause with the predicates, then the dataset's columns", () => {
    const suggested = labels("SELECT * FROM spans WHERE |");
    expect(suggested.slice(0, 3)).toEqual(PREDICATES);
    expect(suggested).toEqual(
      expect.arrayContaining([
        "SEARCH_TEXT",
        "ANY_ATTR_CONTAINS",
        "trace_id",
        "status",
        "AND",
      ]),
    );
    expect(suggested).not.toContain("SHOW TREE");
  });

  it("offers functions but no predicates outside WHERE", () => {
    const suggested = labels("SELECT | FROM spans");
    expect(suggested).toContain("PASS_AT_K");
    expect(suggested).toContain("trace_id");
    for (const predicate of PREDICATES)
      expect(suggested).not.toContain(predicate);
  });

  it("inserts predicates as snippets over the word being typed", () => {
    expect(complete("SELECT * FROM spans WHERE traj|").suggestions[0]).toEqual(
      expect.objectContaining({
        label: "TRAJECTORY",
        filterText: "TRAJECTORY",
        snippet: true,
      }),
    );
    expect(accept("SELECT * FROM spans WHERE traj|")).toBe(
      "SELECT * FROM spans WHERE TRAJECTORY '${1:LLM -> TOOL(ERROR)}'",
    );
  });

  it("keeps the catalog rules of the SQL provider", () => {
    expect(labels("SELECT * FROM |")).toEqual(["spans", "sessions"]);
    expect(labels("SELECT s.| FROM spans s")).toEqual(["trace_id", "status"]);
  });

  it.each([
    ["SHOW |", ["TREE"]],
    ["DIFF tr|", ["TRAJECTORIES"]],
    ["DIFF TRAJECTORIES 'a' |", ["VS"]],
    ["ANALYZE |", []],
    ["CLUSTER |", ["FAILURES", "SPANS", "TRACES", "USERS", "SESSIONS"]],
    ["CLUSTER FAILURES |", ["K"]],
    ["CLUSTER FAILURES K = 5 |", ["WHERE"]],
    ["SHOW TREE 'a' |", []],
  ])("suggests only what may follow %s", (marked, expected) => {
    expect(labels(marked)).toEqual(expected);
  });

  it("completes a CLUSTER filter with the columns of spans, whatever it clusters", () => {
    for (const target of ["FAILURES", "SESSIONS"])
      expect(labels(`CLUSTER ${target} K = 5 WHERE |`).slice(0, 2)).toEqual([
        "trace_id",
        "status",
      ]);
    // The server refuses a column of sessions here.
    expect(labels("CLUSTER SESSIONS K = 5 WHERE lo|")).toEqual([]);
    expect(accept("CLUSTER SESSIONS K = 5 WHERE st|")).toBe(
      "CLUSTER SESSIONS K = 5 WHERE `status`",
    );
    // TrajectDB rejects search predicates in a CLUSTER filter.
    for (const predicate of PREDICATES)
      expect(labels("CLUSTER FAILURES K = 5 WHERE |")).not.toContain(predicate);
  });

  it("offers TOP after a SIMILAR_TO description", () => {
    expect(labels("SELECT * FROM spans WHERE SIMILAR_TO 'x' |")[0]).toBe("TOP");
    expect(labels("SELECT * FROM spans WHERE MATCHES 'x' |")).not.toContain(
      "TOP",
    );
  });

  it("completes kinds and statuses inside a trajectory pattern only", () => {
    expect(labels("SELECT * FROM spans WHERE TRAJECTORY 'LLM -> to|'")).toEqual(
      ["TOOL"],
    );
    expect(accept("SELECT * FROM spans WHERE TRAJECTORY 'LLM -> to|'")).toBe(
      "SELECT * FROM spans WHERE TRAJECTORY 'LLM -> TOOL'",
    );
    expect(labels("SELECT * FROM spans WHERE TRAJECTORY 'TOOL(|")).toEqual([
      "OK",
      "ERROR",
      "UNSET",
    ]);
    expect(labels("SELECT * FROM spans WHERE MATCHES 'to|'")).toEqual([]);
    expect(labels("SHOW TREE '|'")).toEqual([]);
    expect(labels("-- TRAJECTORY '|")).toEqual([]);
  });

  it("adds nothing to SQL completion", () => {
    const query = "SELECT * FROM spans WHERE ";
    const suggested = getSQLCompletions(
      query,
      query.length,
      datasets,
    ).suggestions.map((item) => item.label);
    for (const word of [...PREDICATES, ...COMMANDS, "SEARCH_TEXT"])
      expect(suggested).not.toContain(word);
  });
});
