import { describe, expect, it } from "vitest";
import { computeCallMetrics, enrichTurns } from "../transcriptUtils";

describe("enrichTurns", () => {
  it("preserves structured function calls through normalization", () => {
    const toolCalls = [{ name: "lookup_order", arguments: { id: 12 } }];
    const [turn] = enrichTurns([
      { speaker_role: "tool", content: "Function call", tool_calls: toolCalls },
    ]);
    expect(turn.toolCalls).toEqual(toolCalls);
    expect(turn.role).toBe("tool");
  });

  it("does not infer voice timing or interruptions for chat turns", () => {
    const turns = enrichTurns(
      [
        {
          role: "user",
          content: "first message",
          startTimeSeconds: 1_757_400_000_000,
          duration: 12,
        },
        {
          role: "assistant",
          content: "second message",
          startTimeSeconds: 1_757_400_001_000,
          duration: 10,
        },
      ],
      { enableTemporalFeatures: false },
    );

    expect(turns).toHaveLength(2);
    expect(turns.map((turn) => turn.content)).toEqual([
      "first message",
      "second message",
    ]);
    expect(turns.every((turn) => turn.start == null)).toBe(true);
    expect(turns.every((turn) => turn.end == null)).toBe(true);
    expect(turns.every((turn) => turn.overlapsPrev === false)).toBe(true);
  });

  it("continues to detect genuine overlapping voice turns by default", () => {
    const turns = enrichTurns([
      { role: "user", content: "hello", start: 0, duration: 2 },
      { role: "assistant", content: "hi", start: 1, duration: 2 },
    ]);

    expect(turns[1].overlapsPrev).toBe(true);
  });

  it("does not count a world action as speech: no interruption, and the gap between the turns around it stays", () => {
    const turns = enrichTurns([
      { role: "assistant", content: "One moment", start: 0, end: 6 },
      { role: "world_actor", content: "Committed · crm.note", start: 3 },
      { role: "user", content: "Thanks", start: 7, end: 8 },
    ]);

    const [agent, action, user] = turns;
    expect(agent.role).toBe("assistant");
    expect(action.overlapsPrev).toBe(false);
    expect(user.silenceBefore).toBe(1);
    expect(computeCallMetrics(turns).interruptionCount).toBe(0);
  });

  it("counts the words of a chat turn whose parts carry their text as content", () => {
    const turns = enrichTurns([
      {
        role: "user",
        messages: ["Where is my order"],
        content: [{ role: "user", content: "Where is my order" }],
      },
    ]);
    expect(computeCallMetrics(turns).wordCount).toBe(4);
  });

  it("prefers server ttfwMs and otherwise measures the first assistant turn from mediaConnectedOffsetMs", () => {
    const turns = enrichTurns([
      { role: "user", content: "Hello?", start: 2, end: 3 },
      { role: "assistant", content: "Hi!", start: 13.5, end: 15 },
    ]);

    expect(
      computeCallMetrics(turns, {
        ttfwMs: 1200,
        mediaConnectedOffsetMs: 12_000,
      }).timeToFirstWord,
    ).toBe(1.2);
    expect(
      computeCallMetrics(turns, { ttfwMs: 0 }).timeToFirstWord,
    ).toBe(0);
    expect(
      computeCallMetrics(turns, { mediaConnectedOffsetMs: 12_000 })
        .timeToFirstWord,
    ).toBe(1.5);
    expect(
      computeCallMetrics(turns, { mediaConnectedOffsetMs: 15_000 })
        .timeToFirstWord,
    ).toBeNull();
    expect(computeCallMetrics(turns).timeToFirstWord).toBe(13.5);
    expect(
      computeCallMetrics(
        enrichTurns([{ role: "user", content: "Anyone?", start: 2, end: 3 }]),
      ).timeToFirstWord,
    ).toBeNull();
  });
});
