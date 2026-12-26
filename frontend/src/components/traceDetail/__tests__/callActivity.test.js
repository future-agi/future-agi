import { describe, expect, it } from "vitest";
import {
  MAX_ACTIVITY,
  buildCallActivity,
  turnWallMs,
  utcMs,
  withTurnIds,
} from "../callActivity";

const T0 = Date.parse("2026-11-24T10:00:00.000Z");
// An ISO time `offset` milliseconds after T0.
const at = (offset) => new Date(T0 + offset).toISOString();

const node = (id, fields = {}, children = []) => ({
  observation_span: {
    id,
    name: id,
    observation_type: "unknown",
    start_time: at(0),
    end_time: at(7000),
    ...fields,
  },
  children,
});

// A tool span carrying payloads that must never reach an activity row.
const toolNode = (id, start, end, fields = {}) =>
  node(id, {
    observation_type: "tool",
    start_time: at(start),
    end_time: end === null ? null : at(end),
    input: { secret: "canary-in" },
    output: { secret: "canary-out" },
    ...fields,
  });

// The LiveKit shape: tools sit under agent_session, below the call root.
const callTree = (tools, rootFields = {}) => [
  node("root", { observation_type: "conversation", ...rootFields }, [
    node("session", {}, tools),
  ]),
];

// Three utterances, each stating its wall-clock time.
const timedSpeech = [
  { role: "user", content: "Is my order on its way?", timestamp: at(500) },
  {
    role: "assistant",
    content: "I'm checking your order.",
    timestamp: at(2500),
  },
  { role: "assistant", content: "It shipped today.", timestamp: at(4500) },
];

// The activity of a call whose root holds `tools`, for `transcript`.
const activityFor = (tools, transcript) => {
  const tree = callTree(tools);
  return buildCallActivity({ tree, rootSpanId: "root", transcript }).activity;
};

describe("utcMs and turnWallMs", () => {
  it("reads API times without a zone as UTC and rejects loose dates", () => {
    expect(utcMs("2026-11-24T10:00:00.000")).toBe(T0);
    expect(utcMs("2026-11-24 10:00:00")).toBe(T0);
    expect(utcMs("2026-11-24T10:00:00Z")).toBe(T0);
    expect(utcMs("2026-11-24T15:30:00+05:30")).toBe(T0);
    expect(utcMs("")).toBeNull();
    expect(utcMs(42)).toBeNull();
    // Date.parse would accept these, but none states an instant.
    expect(utcMs("12/31")).toBeNull();
    expect(utcMs("2026-11-24")).toBeNull();
    expect(utcMs("Tue Nov 24 2026")).toBeNull();
  });

  it("finds a stated wall-clock time and never builds one from call-relative seconds", () => {
    expect(turnWallMs({ timestamp: at(500) })).toBe(T0 + 500);
    expect(turnWallMs({ timeStamp: at(500) })).toBe(T0 + 500);
    // Relative seconds are skipped for a later key that states the time.
    expect(turnWallMs({ start_time_seconds: 0.5, time: at(500) })).toBe(
      T0 + 500,
    );
    // Epoch milliseconds and epoch seconds.
    expect(turnWallMs({ start_time: T0 + 500 })).toBe(T0 + 500);
    expect(turnWallMs({ startTimeSeconds: (T0 + 500) / 1000 })).toBe(T0 + 500);
    expect(turnWallMs({ start_time_seconds: 0.5 })).toBeNull();
    expect(turnWallMs({ start: "2.5" })).toBeNull();
    expect(turnWallMs({ time: "12/31" })).toBeNull();
    expect(turnWallMs({})).toBeNull();
  });
});

describe("withTurnIds", () => {
  it("keeps the ids rows already have and never generates a duplicate", () => {
    const rows = [
      { id: "call-turn-1", role: "user", content: "a" },
      { role: "assistant", content: "b" },
      { id: 7, role: "user", content: "c" },
      { role: "assistant", content: "d" },
    ];
    const ids = withTurnIds(rows).map((row) => row.id);

    expect(ids).toEqual(["call-turn-1", "call-turn-1-1", 7, "call-turn-3"]);
    expect(new Set(ids.map(String)).size).toBe(rows.length);
    // A row that already had an id is returned as is.
    expect(withTurnIds(rows)[0]).toBe(rows[0]);
    expect(withTurnIds(undefined)).toEqual([]);
  });
});

describe("buildCallActivity", () => {
  it("places a tool between the utterances around it on the shared wall clock", () => {
    const { transcript, activity } = buildCallActivity({
      tree: callTree([toolNode("lookup", 3000, 4000)]),
      rootSpanId: "root",
      transcript: timedSpeech,
    });

    expect(transcript.map((turn) => turn.id)).toEqual([
      "call-turn-0",
      "call-turn-1",
      "call-turn-2",
    ]);
    expect(activity).toEqual([
      {
        key: "lookup",
        spanId: "lookup",
        name: "lookup",
        mcp: false,
        failed: false,
        startMs: 3000,
        endMs: 4000,
        interleaved: true,
        anchorTurnId: "call-turn-2",
      },
    ]);
  });

  it("puts speech first on a tie and a late tool after the last utterance", () => {
    const activity = activityFor(
      [toolNode("tie", 2500, 2600), toolNode("late", 6500, 6800)],
      timedSpeech,
    );

    expect(activity.map((row) => [row.key, row.anchorTurnId])).toEqual([
      ["tie", "call-turn-2"],
      ["late", null],
    ]);
  });

  it("groups tools apart from utterances timed only from the call start", () => {
    const relative = timedSpeech.map(({ timestamp, ...turn }, i) => ({
      ...turn,
      start_time_seconds: [0.5, 2.5, 4.5][i],
    }));
    const activity = activityFor([toolNode("lookup", 3000, 4000)], relative);

    expect(activity).toHaveLength(1);
    expect(activity[0]).toMatchObject({ interleaved: false, startMs: 3000 });
    expect(activity[0]).not.toHaveProperty("anchorTurnId");
  });

  it("groups every tool when an utterance has no wall clock or nothing was said", () => {
    const oneUntimed = [
      ...timedSpeech.slice(0, 2),
      { role: "assistant", content: "x" },
    ];
    const tools = [toolNode("lookup", 3000, 4000)];
    for (const transcript of [oneUntimed, [], undefined]) {
      const activity = activityFor(tools, transcript);
      expect(activity.map((row) => row.interleaved)).toEqual([false]);
    }
  });

  it("leaves system rows out when deciding whether speech shares the clock", () => {
    const transcript = [{ role: "system", content: "prompt" }, ...timedSpeech];
    const activity = activityFor([toolNode("lookup", 3000, 4000)], transcript);

    expect(activity[0]).toMatchObject({
      interleaved: true,
      anchorTurnId: "call-turn-3",
    });
  });

  it("reads tools only from the subtree of the chosen call root", () => {
    const tree = [
      ...callTree([toolNode("mine", 3000, 4000)]),
      node("other-root", { observation_type: "conversation" }, [
        toolNode("theirs", 3000, 4000),
      ]),
      toolNode("orphan", 3000, 4000),
    ];
    const keysFor = (rootSpanId) => {
      const { activity } = buildCallActivity({
        tree,
        rootSpanId,
        transcript: timedSpeech,
      });
      return activity.map((row) => row.key);
    };

    expect(keysFor("root")).toEqual(["mine"]);
    expect(keysFor("missing")).toEqual([]);
    expect(keysFor(null)).toEqual([]);
  });

  it("gives a finish only for a recorded end at or after the start", () => {
    const activity = activityFor(
      [
        toolNode("no-end", 1000, null, { latency_ms: 0 }),
        toolNode("backwards", 2000, 1500),
        toolNode("no-start", null, 4000, { start_time: "" }),
      ],
      [],
    );

    expect(activity.map((row) => [row.key, row.startMs, row.endMs])).toEqual([
      ["no-end", 1000, null],
      ["backwards", 2000, null],
      ["no-start", null, null],
    ]);
  });

  it("names the tool, flags MCP and failure only on evidence, and copies no payload", () => {
    const activity = activityFor(
      [
        toolNode("a", 1000, 1200, {
          name: "function_tool",
          span_attributes: {
            "gen_ai.tool.name": "lookup_order",
            "mcp.method.name": "tools/call",
          },
          status: "ERROR",
        }),
        toolNode("b", 2000, 2100, {
          span_attributes: { "lk.function_tool.is_error": true },
        }),
        toolNode("c", 3000, 3100, {
          span_attributes: { "tool.name": "refund" },
        }),
      ],
      [],
    );

    expect(activity.map((row) => [row.name, row.mcp, row.failed])).toEqual([
      ["lookup_order", true, true],
      ["b", false, true],
      ["refund", false, false],
    ]);
    expect(JSON.stringify(activity)).not.toMatch(/canary/);
  });

  it("anchors tools only among speech, not tool results or actor actions", () => {
    const transcript = [
      timedSpeech[0],
      timedSpeech[1],
      // Untimed, but not speech, so the speech clock still holds.
      { role: "tool", content: "{}" },
      { role: "world_actor", content: "hangs up" },
      // Timed, yet a function result is never the turn a tool sits before.
      { role: "function", content: "{}", timestamp: at(3500) },
      timedSpeech[2],
    ];
    const activity = activityFor([toolNode("lookup", 3000, 4000)], transcript);

    expect(activity[0]).toMatchObject({
      interleaved: true,
      anchorTurnId: "call-turn-5",
    });
  });

  it("groups the tools when the shown turn order contradicts the wall clock", () => {
    // A states only its wall clock (+1 s). B also states a recording offset
    // of 3 s, which the transcript sorts by, so B is shown before A.
    const transcript = [
      { role: "user", content: "A", timestamp: at(1000) },
      {
        role: "assistant",
        content: "B",
        timestamp: at(3000),
        start_time_seconds: 3,
      },
    ];
    const activity = activityFor(
      [toolNode("early", 500, 600), toolNode("middle", 2000, 2100)],
      transcript,
    );

    expect(activity.map((row) => [row.key, row.interleaved])).toEqual([
      ["early", false],
      ["middle", false],
    ]);
  });

  it("finds LiveKit's function-tool span by the tool it names, typed or not", () => {
    const activity = activityFor(
      [
        // As LiveKit exports it: nothing typed the span.
        toolNode("native", 1000, 1200, {
          name: "function_tool",
          observation_type: "unknown",
          span_attributes: {
            "lk.function_tool.id": "call_1",
            "lk.function_tool.name": "lookup_order",
            "lk.function_tool.arguments": "canary-args",
          },
        }),
        // Untyped and naming no tool: not a tool.
        toolNode("plain", 1500, 1600, {
          name: "function_tool",
          observation_type: "unknown",
        }),
        // The same span as traceAI maps it.
        toolNode("mapped", 2000, 2100, {
          name: "function_tool",
          span_attributes: { "lk.function_tool.name": "refund" },
        }),
      ],
      [],
    );

    expect(activity.map((row) => [row.key, row.name])).toEqual([
      ["native", "lookup_order"],
      ["mapped", "refund"],
    ]);
    expect(JSON.stringify(activity)).not.toMatch(/canary/);
  });

  it("leaves its inputs untouched, keeps existing ids and caps the rows", () => {
    const transcript = [
      { id: 7, role: "user", content: "hi", timestamp: at(0) },
    ];
    const tree = callTree(
      Array.from({ length: MAX_ACTIVITY + 5 }, (_, i) =>
        toolNode(`t${String(i).padStart(4, "0")}`, 100 + i, 200 + i),
      ),
    );
    const before = JSON.stringify({ transcript, tree });

    const result = buildCallActivity({ tree, rootSpanId: "root", transcript });

    expect(JSON.stringify({ transcript, tree })).toBe(before);
    expect(result.transcript[0].id).toBe(7);
    expect(result.activity).toHaveLength(MAX_ACTIVITY);
  });
});
