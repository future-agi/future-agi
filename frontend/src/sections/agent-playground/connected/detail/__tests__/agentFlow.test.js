import { describe, it, expect } from "vitest";
import { MULTI_AGENT_STORED_AGENT } from "src/api/agents/_fixtures/agentDetail";
import {
  buildAgentFlow,
  edgeHandles,
  graphHeight,
  isBackEdge,
  layoutAgentFlow,
  unitName,
} from "../agentFlow";

const unit = (id, transitions = [], extra = {}) => ({
  id,
  shape: "external",
  instructions: `${id} prompt`,
  tools: [],
  transitions,
  ...extra,
});

const edgePairs = (flow) => flow.edges.map((e) => `${e.source}->${e.target}`);

describe("unitName", () => {
  it.each([
    ["main", "Main"],
    ["data-analyst", "Data analyst"],
    ["seat_booking_agent", "Seat booking agent"],
    ["researcher", "Researcher"],
    ["prompt_2", "Prompt 2"],
    ["SeatBooking", "Seat booking"],
    ["FAQ_agent", "FAQ agent"],
    ["graph:billing.refund", "Graph billing refund"],
  ])("reads %s as %s", (id, name) => {
    expect(unitName(id)).toBe(name);
  });

  it("numbers a unit with no id by its place", () => {
    expect(unitName(null, 2)).toBe("Agent 3");
    expect(unitName("", 0)).toBe("Agent 1");
  });
});

describe("buildAgentFlow", () => {
  it("names a coordinator with workers and makes one edge per transition", () => {
    const flow = buildAgentFlow(
      MULTI_AGENT_STORED_AGENT.agent.behaviour,
      [],
      "main",
    );
    expect(flow.units.map((u) => u.name)).toEqual([
      "Main",
      "Researcher",
      "Data analyst",
      "Seat booking agent",
    ]);
    expect(flow.units.map((u) => u.role)).toEqual([
      "Coordinator · starts the conversation",
      "Agent",
      "Agent",
      "Agent",
    ]);
    expect(flow.isChain).toBe(false);
    expect(edgePairs(flow)).toEqual([
      "main->researcher",
      "main->data-analyst",
      "main->seat_booking_agent",
      "researcher->main",
      "researcher->data-analyst",
      "data-analyst->researcher",
    ]);
  });

  it("keeps hand-backs and two-way hand-offs as separate edges", () => {
    const flow = buildAgentFlow(
      [unit("main", ["a"]), unit("a", ["main", "b"]), unit("b", ["a"])],
      [],
    );
    expect(edgePairs(flow)).toEqual(["main->a", "a->main", "a->b", "b->a"]);
  });

  it("drops transitions to unknown ids, to itself and repeats", () => {
    const flow = buildAgentFlow(
      [unit("main", ["ghost", "main", "worker", "worker"]), unit("worker")],
      [],
    );
    expect(edgePairs(flow)).toEqual(["main->worker"]);
    expect(flow.units[0].transitions).toEqual(["worker"]);
  });

  it("reads a prompt chain as steps", () => {
    const flow = buildAgentFlow(
      [
        unit("main", ["prompt_2"]),
        unit("prompt_2", ["prompt_3"]),
        unit("prompt_3"),
      ],
      [],
    );
    expect(flow.isChain).toBe(true);
    expect(flow.units.map((u) => u.role)).toEqual([
      "Step 1",
      "Step 2",
      "Step 3",
    ]);
  });

  it("is not a chain when a step skips ahead, loops back or is unlinked", () => {
    const skips = buildAgentFlow(
      [unit("main", ["c"]), unit("b", ["c"]), unit("c")],
      [],
    );
    const loops = buildAgentFlow(
      [unit("main", ["b"]), unit("b", ["main"])],
      [],
    );
    const unlinked = buildAgentFlow([unit("main"), unit("b")], [], "main");
    [skips, loops, unlinked].forEach((flow) =>
      expect(flow.isChain).toBe(false),
    );
    expect(unlinked.units[0].role).toBe(
      "Coordinator · starts the conversation",
    );
  });

  it("never breaks on missing fields", () => {
    const flow = buildAgentFlow(
      [
        { id: "main", instructions: null },
        null,
        { id: "worker", tools: null, transitions: "main" },
        {},
      ],
      null,
      "main",
    );
    expect(flow.units).toHaveLength(3);
    expect(flow.units[0]).toMatchObject({
      instructions: null,
      tools: [],
      transitions: [],
      isEntry: true,
    });
    expect(flow.units[2].name).toBe("Agent 3");
    expect(flow.edges).toEqual([]);
    expect(flow.handoffsMissing).toBe(false);
  });

  it("gives repeated ids their own keys and sends transitions to the first", () => {
    const flow = buildAgentFlow(
      [unit("main", ["dup"]), unit("dup"), unit("dup")],
      [],
    );
    expect(flow.units.map((u) => u.key)).toEqual(["main", "dup", "unit-3"]);
    expect(edgePairs(flow)).toEqual(["main->dup"]);
  });

  it("says hand-offs are missing only for two or more units", () => {
    const gaps = ["flow_not_described"];
    expect(
      buildAgentFlow([unit("main"), unit("b")], gaps).handoffsMissing,
    ).toBe(true);
    expect(buildAgentFlow([unit("main")], gaps).handoffsMissing).toBe(false);
    expect(
      buildAgentFlow([unit("main"), unit("b")], ["tools_not_described"])
        .handoffsMissing,
    ).toBe(false);
  });

  it("names the entry it is given even when it is not first", () => {
    const flow = buildAgentFlow(
      [
        unit("billing"),
        unit("supervisor", ["billing", "technical"], { instructions: null }),
        unit("technical"),
      ],
      [],
      "supervisor",
    );
    expect(flow.hasEntry).toBe(true);
    expect(flow.units.map((u) => [u.id, u.isEntry, u.role])).toEqual([
      ["billing", false, "Agent"],
      ["supervisor", true, "Coordinator · starts the conversation"],
      ["technical", false, "Agent"],
    ]);
  });

  it.each([null, undefined, "gone"])(
    "picks no entry of its own when it is given %s",
    (flowEntry) => {
      const flow = buildAgentFlow(
        [
          unit("main", ["billing", "technical"]),
          unit("billing"),
          unit("technical"),
        ],
        [],
        flowEntry,
      );
      expect(flow.hasEntry).toBe(false);
      expect(flow.units.map((u) => u.role)).toEqual([
        "Agent",
        "Agent",
        "Agent",
      ]);
    },
  );

  it("shows a prompt exactly as it is given", () => {
    const instructions = '"Help.\\n" + _load_skill("refund-policy")';
    const flow = buildAgentFlow(
      [unit("billing", [], { instructions }), unit("technical")],
      [],
    );
    expect(flow.units[0].instructions).toBe(instructions);
  });
});

describe("layoutAgentFlow", () => {
  it("places every unit, the entry on top, even with cycles and loose units", () => {
    const flow = buildAgentFlow(
      [
        unit("main", ["a"]),
        unit("a", ["b"]),
        unit("b", ["main"]),
        unit("loose"),
      ],
      [],
      "main",
    );
    const at = layoutAgentFlow(flow.units, flow.edges);
    expect(Object.keys(at)).toEqual(["main", "a", "b", "loose"]);
    Object.values(at).forEach((p) => {
      expect(Number.isFinite(p.x)).toBe(true);
      expect(Number.isFinite(p.y)).toBe(true);
    });
    expect(at.main.y).toBeLessThan(at.a.y);
    expect(at.a.y).toBeLessThan(at.b.y);
  });
});

describe("edgeHandles", () => {
  it("runs down for a forward edge and around the side for a hand-back", () => {
    expect(edgeHandles({ x: 0, y: 0 }, { x: 0, y: 100 })).toEqual({
      sourceHandle: "bottom",
      targetHandle: "top",
    });
    expect(edgeHandles({ x: 0, y: 100 }, { x: 0, y: 0 })).toEqual({
      sourceHandle: "right-out",
      targetHandle: "right-in",
    });
    expect(edgeHandles({ x: -50, y: 100 }, { x: 0, y: 0 })).toEqual({
      sourceHandle: "left-out",
      targetHandle: "left-in",
    });
    expect(edgeHandles({ x: 0, y: 0 }, { x: 100, y: 0 })).toEqual({
      sourceHandle: "right-out",
      targetHandle: "left-in",
    });
  });
  it("runs right for a forward LR edge and flags back edges in both directions", () => {
    expect(edgeHandles({ x: 0, y: 0 }, { x: 200, y: 0 }, "LR")).toEqual({
      sourceHandle: "right-out",
      targetHandle: "left-in",
    });
    expect(edgeHandles({ x: 200, y: 0 }, { x: 0, y: 0 }, "LR")).toEqual({
      sourceHandle: "bottom",
      targetHandle: "bottom-in",
    });
    expect(isBackEdge({ x: 0, y: 100 }, { x: 0, y: 0 }, "TB")).toBe(true);
    expect(isBackEdge({ x: 0, y: 0 }, { x: 0, y: 100 }, "TB")).toBe(false);
    expect(isBackEdge({ x: 200, y: 0 }, { x: 0, y: 0 }, "LR")).toBe(true);
    expect(isBackEdge({ x: 0, y: 0 }, { x: 200, y: 0 }, "LR")).toBe(false);
  });
});

describe("graphHeight", () => {
  it("is 320 up to six agents, grows with more and stops at 480", () => {
    expect(graphHeight(2)).toBe(320);
    expect(graphHeight(6)).toBe(320);
    expect(graphHeight(8)).toBe(400);
    expect(graphHeight(40)).toBe(480);
  });
});
