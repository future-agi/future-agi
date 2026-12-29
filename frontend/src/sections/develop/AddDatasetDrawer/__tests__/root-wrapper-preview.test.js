import { describe, expect, it } from "vitest";
import { parseImport } from "../importFile";

describe("root wrapper preview", () => {
  it("unwraps every consecutive root wrapper and restores the original preview", () => {
    const text = '[{"a":{"b":{"c":{"d":{"e":5}}}}}]';

    expect(parseImport(text, "json", { flatten: true })).toMatchObject({
      columns: ["e"],
      rows: [["5"]],
      records: [{ e: 5 }],
      total: 1,
      errors: [],
      problem: null,
    });
    expect(parseImport(text, "json", { flatten: false })).toMatchObject({
      columns: ["a"],
      rows: [['{"b":{"c":{"d":{"e":5}}}}']],
      records: [{ a: { b: { c: { d: { e: 5 } } } } }],
    });
  });

  it("keeps the nested flatten depth independent of root wrapper depth", () => {
    const text =
      '[{"a":{"b":{"c":{"d":{"marker":"007","payload":{"one":{"two":{"three":5}}}}}}}}]';

    expect(parseImport(text, "json", { flatten: true })).toMatchObject({
      columns: ["marker", "payload.one.two"],
      rows: [["007", '{"three":5}']],
      records: [{ marker: "007", "payload.one.two": { three: 5 } }],
      total: 1,
      errors: [],
      problem: null,
    });
  });
});
