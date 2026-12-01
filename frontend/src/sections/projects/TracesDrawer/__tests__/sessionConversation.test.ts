import { describe, expect, it } from "vitest";

import {
  MIN_BAR_PCT,
  agentText,
  buildConversation,
  buildTimeline,
  readableText,
  searchTurns,
  userText,
  type SessionTraceRow,
} from "../sessionConversation";

const chat = (...messages: [string, unknown][]) =>
  JSON.stringify(messages.map(([role, content]) => ({ role, content })));

describe("userText", () => {
  it("reads plain text as is", () => {
    expect(userText("hello")).toBe("hello");
  });

  it("takes the last user message of a chat array, not the history", () => {
    const input = chat(
      ["system", "be brief"],
      ["user", "first question"],
      ["assistant", "first answer"],
      ["user", "second question"],
    );
    expect(userText(input)).toBe("second question");
  });

  it("reads a text field of an object", () => {
    expect(userText(JSON.stringify({ query: "find refunds" }))).toBe(
      "find refunds",
    );
  });

  it("reads messages under an object", () => {
    const input = JSON.stringify({
      messages: [{ role: "human", content: "hi" }],
    });
    expect(userText(input)).toBe("hi");
  });

  it("keeps invalid JSON and empty values readable", () => {
    expect(userText("{not json")).toBe("{not json");
    expect(userText(null)).toBe("");
    expect(userText(undefined)).toBe("");
  });

  it("stringifies non-text content of the user message", () => {
    const input = chat(["user", [{ type: "text", text: "look" }]]);
    expect(userText(input)).toBe('[{"type":"text","text":"look"}]');
  });
});

describe("agentText", () => {
  it("takes the last agent message, so a trace adds only its reply", () => {
    const output = chat(
      ["user", "q"],
      ["assistant", "draft"],
      ["tool", "result"],
      ["assistant", "final answer"],
    );
    expect(agentText(output)).toBe("final answer");
  });

  it("is empty when a chat array holds no agent message", () => {
    expect(agentText(chat(["user", "only the question"]))).toBe("");
  });

  it("falls back to a text field for an object without messages", () => {
    expect(agentText(JSON.stringify({ output: "done" }))).toBe("done");
  });

  it("reads plain text as is", () => {
    expect(agentText("Sure, here it is.")).toBe("Sure, here it is.");
  });
});

describe("readableText", () => {
  it("replaces media and long binary runs", () => {
    const uri = `data:image/png;base64,${"A".repeat(40)}`;
    expect(readableText(`see ${uri} and ${"Q".repeat(250)} end`)).toBe(
      "see [media] and [binary data] end",
    );
  });
});

const row = (
  id: string,
  input: unknown,
  output: unknown,
  start: string | null,
  latency = 1000,
): SessionTraceRow => ({
  trace_id: id,
  input,
  output,
  system_metrics: { start_time: start, total_latency_ms: latency },
});

describe("buildConversation", () => {
  it("reads traces in order as user then agent turns", () => {
    const turns = buildConversation([
      row("t1", "hi", "hello", "2026-12-01T10:00:00Z"),
      row(
        "t2",
        chat(["user", "hi"], ["assistant", "hello"], ["user", "bye"]),
        "ciao",
        "2026-12-01T10:01:00Z",
      ),
    ]);
    expect(turns.map((t) => [t.traceId, t.role, t.text, t.traceIndex])).toEqual(
      [
        ["t1", "user", "hi", 0],
        ["t1", "agent", "hello", 0],
        ["t2", "user", "bye", 1],
        ["t2", "agent", "ciao", 1],
      ],
    );
    expect(turns[2].key).toBe("t2:user");
    expect(turns[2].startedAt).toBe("2026-12-01T10:01:00Z");
  });

  it("skips empty sides without dropping the trace", () => {
    const turns = buildConversation([row("t1", "", "only output", null)]);
    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({
      role: "agent",
      traceIndex: 0,
      startedAt: null,
    });
  });
});

describe("buildTimeline", () => {
  it("places traces by start and latency across the session", () => {
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 1000),
      row("b", "", "", "2026-12-01T10:00:03Z", 1000),
    ]);
    expect(timeline.lanes).toBe(1);
    expect(timeline.omitted).toBe(0);
    const [a, b] = timeline.bars;
    expect(a).toMatchObject({
      traceId: "a",
      traceIndex: 0,
      lane: 0,
      leftPct: 0,
      widthPct: 25,
    });
    expect(b).toMatchObject({
      traceId: "b",
      traceIndex: 1,
      lane: 0,
      leftPct: 75,
      widthPct: 25,
    });
  });

  it("packs overlapping traces into separate lanes", () => {
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 4000),
      row("b", "", "", "2026-12-01T10:00:01Z", 1000),
      row("c", "", "", "2026-12-01T10:00:05Z", 1000),
    ]);
    expect(timeline.lanes).toBe(2);
    expect(timeline.bars.map((bar) => [bar.traceId, bar.lane])).toEqual([
      ["a", 0],
      ["b", 1],
      ["c", 0],
    ]);
  });

  it("keeps a fast trace visible and omits traces without a start", () => {
    const timeline = buildTimeline([
      row("long", "", "", "2026-12-01T10:00:00Z", 1_000_000),
      row("fast", "", "", "2026-12-01T10:00:10Z", 1),
      row("unknown", "", "", null),
      row("bad", "", "", "not a date"),
    ]);
    expect(timeline.omitted).toBe(2);
    const fast = timeline.bars.find((bar) => bar.traceId === "fast");
    expect(fast?.widthPct).toBeGreaterThanOrEqual(MIN_BAR_PCT);
  });

  it("is empty for no timed traces", () => {
    expect(buildTimeline([])).toEqual({ bars: [], lanes: 0, omitted: 0 });
  });
});

describe("searchTurns", () => {
  const turns = buildConversation([
    row("t1", "Refund my order", "Your refund is on its way", null),
    row("t2", "Thanks for the REFUND", "You're welcome", null),
  ]);

  it("finds every case-insensitive match in reading order", () => {
    expect(searchTurns(turns, "refund")).toEqual([
      { turnKey: "t1:user", start: 0, end: 6 },
      { turnKey: "t1:agent", start: 5, end: 11 },
      { turnKey: "t2:user", start: 15, end: 21 },
    ]);
  });

  it("treats the query literally, not as a pattern", () => {
    const special = buildConversation([
      row("t", "cost is $5.00 (approx)", "", null),
    ]);
    expect(searchTurns(special, "$5.00 (")).toEqual([
      { turnKey: "t:user", start: 8, end: 15 },
    ]);
    expect(searchTurns(special, ".*")).toEqual([]);
  });

  it("keeps offsets on the original text", () => {
    const text = buildConversation([row("t", "İstanbul refund", "", null)]);
    const [match] = searchTurns(text, "refund");
    expect(text[0].text.slice(match.start, match.end)).toBe("refund");
  });

  it("matches nothing for a blank query", () => {
    expect(searchTurns(turns, "   ")).toEqual([]);
  });
});
