import { describe, it, expect } from "vitest";
import { alignTrials } from "../alignTrials";

// A sequence as `sequenceOf` draws it: hand-offs (with their answers) and tool calls, numbered in order.
const seqOf = (...defs) => {
  const steps = defs.map((d, i) => ({ n: i + 1, ...d }));
  const rows = steps.flatMap((s) =>
    s.kind === "tool"
      ? [{ type: "tool", n: s.n }]
      : [
          { type: "go", n: s.n },
          ...(s.answer
            ? [
                {
                  type: s.answer.kind === "answer" ? "back" : s.answer.kind,
                  n: s.n,
                },
              ]
            : []),
        ],
  );
  return { lanes: [], steps, rows };
};
const ask = (to, answer = { kind: "answer" }) => ({
  kind: "handoff",
  from: "coordinator",
  to,
  answer,
});
const noAnswer = (to) => ask(to, { kind: "none", bad: true });
const tool = (name, bad = false) => ({
  kind: "tool",
  from: "coordinator",
  tool: name,
  bad,
});
const shape = (rows) => rows.map((r) => [r.key, !!r.a, !!r.b, r.same]);

describe("alignTrials", () => {
  it("pairs every row of two trials that took the same route the same way", () => {
    const one = seqOf(ask("worker:lookup"), tool("get_order"));
    const rows = alignTrials(
      one,
      seqOf(ask("worker:lookup"), tool("get_order")),
    );
    expect(shape(rows)).toEqual([
      ["go:coordinator>worker:lookup", true, true, true],
      ["back:worker:lookup>coordinator", true, true, true],
      ["tool:coordinator>get_order", true, true, true],
    ]);
  });

  it("marks a row both trials have but that went differently, by its outcome and never its words", () => {
    const a = seqOf(ask("worker:refund", { kind: "answer", label: "done" }));
    const b = seqOf(noAnswer("worker:refund"));
    // The answer and the missing answer are one row: the refund worker answered in one trial and not the other.
    expect(shape(alignTrials(a, b))).toEqual([
      ["go:coordinator>worker:refund", true, true, true],
      ["back:worker:refund>coordinator", true, true, false],
    ]);
    // Same words, different outcome: a tool that failed in one trial only.
    const t = alignTrials(seqOf(tool("refund")), seqOf(tool("refund", true)));
    expect(shape(t)).toEqual([["tool:coordinator>refund", true, true, false]]);
  });

  it("keeps a step only one trial took on its own row, said as not asked", () => {
    const rows = alignTrials(
      seqOf(ask("worker:lookup")),
      seqOf(ask("worker:lookup"), ask("worker:refund")),
    );
    const extra = rows.filter((r) => !r.a);
    expect(extra.map((r) => r.key)).toEqual([
      "go:coordinator>worker:refund",
      "back:worker:refund>coordinator",
    ]);
    expect(extra.every((r) => !r.partner)).toBe(true);
  });

  it("points a step taken at another moment at its partner in the other trial", () => {
    const rows = alignTrials(
      seqOf(tool("a"), tool("b")),
      seqOf(tool("b"), tool("a")),
    );
    const lone = rows.filter((r) => !(r.a && r.b));
    expect(lone).toHaveLength(2);
    expect(lone[0].partner).toBe(lone[1].a || lone[1].b);
    expect(lone[1].partner).toBe(lone[0].a || lone[0].b);
  });
});
