import { describe, expect, it } from "vitest";
import { columnCatalog } from "../leaderboardColumns";

const DEFS = [
  { key: "eval:lat", name: "latency_ms", kind: "eval", output_type: "numeric" },
  {
    key: "eval:acc",
    name: "answer_correctness",
    kind: "eval",
    output_type: "pass_fail",
  },
  { key: "eval:help", name: "Helpfulness", kind: "eval", output_type: "score" },
];

describe("leaderboard column labels for evals", () => {
  const labelOf = (id) =>
    columnCatalog(DEFS, []).find((c) => c.id === id)?.label;

  it("names an eval in words with its unit", () => {
    expect(labelOf("eval:lat")).toBe("Latency");
    expect(labelOf("eval:acc")).toBe("Answer correctness");
  });

  it("keeps a name the author wrote in words", () => {
    expect(labelOf("eval:help")).toBe("Helpfulness");
  });
});
