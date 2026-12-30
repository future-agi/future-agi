import { describe, expect, it } from "vitest";
import {
  dialectLabel,
  isStandaloneAtql,
  normalizeDialect,
  showTreeQuery,
} from "./queryDialect";
import { ATQL_TEMPLATES, examplesFor, INITIAL_ATQL } from "./atqlTemplates";

describe("query dialect", () => {
  it.each([undefined, null, "", "sql", "other"])(
    "reads %s as SQL, as queries saved before ATQL have none",
    (value) => {
      expect(normalizeDialect(value)).toBe("sql");
      expect(dialectLabel(value)).toBe("SQL");
    },
  );
  it("labels ATQL", () => {
    expect(normalizeDialect("atql")).toBe("atql");
    expect(dialectLabel("atql")).toBe("ATQL");
  });

  it.each([
    "SHOW TREE 'x'",
    "  show tree 'x'",
    "-- the slow one\nSHOW TREE 'x'",
    "/* a */ DIFF TRAJECTORIES 'a' VS 'b'",
    "ANALYZE VOICE 's'",
    "CLUSTER FAILURES K = 5",
  ])("recognises a standalone command: %s", (text) => {
    expect(isStandaloneAtql("atql", text)).toBe(true);
    expect(isStandaloneAtql("sql", text)).toBe(false);
  });
  it.each([
    "",
    "SELECT 1",
    "WITH t AS (SELECT 1) SELECT * FROM t",
    "SELECT * FROM spans WHERE TRAJECTORY 'LLM'",
    "-- SHOW TREE 'x'\nSELECT 1",
    "SELECT 'SHOW TREE'",
  ])("leaves a tabular query chartable: %s", (text) => {
    expect(isStandaloneAtql("atql", text)).toBe(false);
  });

  it.each([
    "4bf92f3577b34da6a3ce929d0e0e4736",
    "0195a2b4-7c1d-7e3f-8a9b-0c1d2e3f4a5b",
  ])("builds SHOW TREE for the trace ID %s", (id) => {
    expect(showTreeQuery(id)).toBe(`SHOW TREE '${id}'`);
  });
  it.each([
    null,
    undefined,
    "",
    "short",
    "x'; DROP TABLE spans; --",
    "4bf92f3577b34da6' OR '1'='1",
  ])("never turns the cell value %s into query text", (value) => {
    expect(showTreeQuery(value)).toBeNull();
  });
});

describe("ATQL templates", () => {
  const standalone = ATQL_TEMPLATES.filter(({ sql }) =>
    isStandaloneAtql("atql", sql),
  );

  it("offers four SELECT queries and one of each standalone command", () => {
    expect(ATQL_TEMPLATES).toHaveLength(8);
    expect(new Set(ATQL_TEMPLATES.map(({ id }) => id)).size).toBe(8);
    expect(
      standalone.map(({ sql }) => sql.split(" ").slice(0, 2).join(" ")),
    ).toEqual([
      "SHOW TREE",
      "DIFF TRAJECTORIES",
      "CLUSTER FAILURES",
      "ANALYZE VOICE",
    ]);
    const selects = ATQL_TEMPLATES.map(({ sql }) => sql).join("\n");
    for (const predicate of [
      "WHERE TRAJECTORY '",
      "WHERE MATCHES '",
      "WHERE SIMILAR_TO '",
      "WHERE ANY_ATTR_CONTAINS('",
    ])
      expect(selects).toContain(predicate);
  });

  it("uses only trajectory syntax TrajectDB parses", () => {
    // KIND, KIND(name, STATUS) or *, then {k}, {>=k} or {==k}, joined by -> or
    // >>. An unknown kind parses as CUSTOM and silently matches nothing.
    const step =
      /^(?:ANY|AGENT|LLM|TOOL|MCP|RETRIEVER|\*)(?:\([^()]*\))?(?:\{(?:>=|==)?\d+\})?$/;
    const patterns = [INITIAL_ATQL, ...ATQL_TEMPLATES.map(({ sql }) => sql)]
      .flatMap((sql) => [...sql.matchAll(/TRAJECTORY '([^']*)'/g)])
      .map(([, pattern]) => pattern);
    expect(patterns).toHaveLength(2);
    for (const pattern of patterns)
      for (const part of pattern.split(/->|>>/))
        expect(part.trim()).toMatch(step);
  });

  it("prefers the catalog's ATQL examples and never mixes dialects", () => {
    const sql = { id: "a", title: "A", sql: "SELECT 1" };
    const atql = { id: "b", title: "B", sql: "SHOW TREE 'x'", dialect: "atql" };
    expect(examplesFor("sql", [sql, atql])).toEqual([sql]);
    expect(examplesFor("atql", [sql, atql])).toEqual([atql]);
    expect(examplesFor("atql", [sql])).toBe(ATQL_TEMPLATES);
    expect(examplesFor("atql")).toBe(ATQL_TEMPLATES);
    expect(examplesFor("sql")).toEqual([]);
  });
});
