import { describe, expect, it } from "vitest";
import { exchangeOf } from "../sessionModel";
import { search } from "../useFind";

const NONE: ReadonlySet<number> = new Set();
const turns = (...said: [string, string][]) =>
  said.map(([input, output], k) =>
    exchangeOf({ trace_id: `0a1b2c3d-000${k}`, input, output }, k),
  );
const REFUND = turns(
  ["Refund my order", "Your refund is on its way"],
  ["Thanks for the REFUND", "You're welcome"],
);
const find = (
  given: ReturnType<typeof turns>,
  query: string,
  more: Partial<Parameters<typeof search>[2]> = {},
) =>
  search(given, query, { raw: false, current: null, callsOpen: NONE, ...more });
/** `[turn, message, start, end, number]` of each match. */
const places = (found: ReturnType<typeof find>) =>
  [...found.finds].flatMap(([turn, one]) =>
    [...one.ranges].flatMap(([message, ranges]) =>
      ranges.map(({ start, end, index }) => [turn, message, start, end, index]),
    ),
  );

describe("search", () => {
  it("finds each place whatever the case, in the order one reads", () => {
    const found = find(REFUND, "refund");
    expect(places(found)).toEqual([
      [0, 0, 0, 6, 0],
      [0, 1, 5, 11, 1],
      [1, 0, 15, 21, 2],
    ]);
    expect(found.total).toBe(3);
    expect([...found.turns]).toEqual([
      [0, 2],
      [1, 1],
    ]);
  });

  it("takes what was typed as it is, never as a pattern", () => {
    const cost = turns(["cost is $5.00 (approx)", ""]);
    expect(places(find(cost, "$5.00 ("))).toEqual([[0, 0, 8, 15, 0]]);
    expect(find(cost, ".*").total).toBe(0);
  });

  it("keeps its places on the text as it was sent", () => {
    const [turn] = turns(["İstanbul refund", ""]);
    const [[, , start, end]] = places(find([turn], "refund"));
    expect(turn.messages[0].text.slice(start, end)).toBe("refund");
  });

  it("finds nothing for a blank query", () => {
    expect(find(REFUND, "   ")).toMatchObject({ total: 0, id: null });
  });

  it("reads a line break and doubled spaces as one space", () => {
    expect(find(turns(["one\n  two", ""]), "one two").total).toBe(1);
  });

  it("counts words of a reply that run across its signs only as it reads", () => {
    const given = turns([
      "",
      "Set **the `limit` higher**, see [the docs](https://a.b)",
    ]);
    expect(find(given, "the limit higher").total).toBe(1);
    expect(find(given, "see the docs").total).toBe(1);
    // Raw shows the signs, and then they count.
    expect(find(given, "the limit higher", { raw: true }).total).toBe(0);
    expect(find(given, "**the `limit`", { raw: true }).total).toBe(1);
  });

  it("goes to a trace by its ID or the beginning of it", () => {
    expect(find(REFUND, "0a1b2c3d0001").id).toBe(1);
    expect(find(REFUND, "0A1B2C3D-0001").id).toBe(1);
    // Words that could be one are searched when no trace begins so.
    const word = turns(["facade is a word", ""]);
    expect(find(word, "facade")).toMatchObject({ id: null, total: 1 });
  });

  it("searches the tool calls of a turn only while they are open", () => {
    const call = [
      exchangeOf(
        {
          trace_id: "t",
          input: JSON.stringify({
            transcript: [
              {
                role: "agent",
                message: "One moment.",
                tool_calls: [{ request_id: "r", tool_name: "find_order" }],
                tool_results: [{ request_id: "r", result_value: "shipped" }],
              },
            ],
          }),
          output: "",
        },
        0,
      ),
    ];
    expect(find(call, "shipped").total).toBe(0);
    expect(find(call, "shipped", { callsOpen: new Set([0]) }).total).toBe(1);
  });

  it("gives a turn the same object for as long as nothing of it changed", () => {
    const kept = new WeakMap();
    const first = find(REFUND, "refund", { kept });
    const second = find(REFUND, "refund", { kept, was: first, current: 2 });
    expect(second.finds.get(0)).toBe(first.finds.get(0));
    expect(second.finds.get(1)).not.toBe(first.finds.get(1));
    expect(second.finds.get(1)?.current).toBe(2);
    // More turns came in: those before them are not drawn again.
    const more = [
      ...REFUND,
      ...turns(["a", "b"], ["c", "d"], ["refund", ""]).slice(2),
    ];
    const third = find(more, "refund", { kept, was: second, current: 2 });
    expect(third.finds.get(0)).toBe(second.finds.get(0));
    expect(third.finds.get(1)).toBe(second.finds.get(1));
    expect(third.total).toBe(4);
  });
});
