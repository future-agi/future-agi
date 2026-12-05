import { describe, expect, it } from "vitest";
import { Position, getBezierPath } from "@xyflow/react";
import { buildFlowData } from "../AgentGraph";
import {
  buildObservedOrderEdges,
  buildTraceGraph,
} from "src/components/traceDetail/buildTraceGraph";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  LAYOUT_NODESEP,
  LAYOUT_RANKSEP_TB,
  STOP_GAP_TB,
} from "../agentGraphLayout";
import {
  OBSERVED_LABEL_CHAR_WIDTH,
  OBSERVED_LABEL_HEIGHT,
  OBSERVED_LABEL_INSET,
  observedOrderEdgePath,
  observedOrderLabel,
  observedOrderLabelWidth,
} from "../observedOrderEdgePath";
import {
  LABEL_OVERLAP_TOLERANCE,
  OBSERVED_LABEL_MAX_PATH_GAP,
  placeObservedOrderLabels,
  topologyLabelSize,
  withObservedOrderLabelPlacements,
} from "../observedOrderLabelLayout";

// The "×N" chips of the "As it ran" layer, checked on laid-out graphs. Each
// layout below is drawn the way ObservedOrderEdge draws it: handles on the
// layout box edges, the edge's own cubic from observedOrderEdgePath, the chip
// at its label_placement when the layout pass set one, sized by
// observedOrderLabelWidth. Three invariants must hold for every chip:
//   1. it covers no node box (Start and Stop included),
//   2. it covers no other observed chip and no topology label,
//   3. it stays within OBSERVED_LABEL_MAX_PATH_GAP of its own curve, or sits
//      against a topology label that its own curve runs through.
//
// jsdom does no layout, so node and chip sizes are the layout model, not
// measured ones. ObservedOrderEdge draws the chip at the modelled size; nodes
// are taken as their AGENT_NODE_WIDTH x AGENT_NODE_HEIGHT layout box.

const W = AGENT_NODE_WIDTH;
const H = AGENT_NODE_HEIGHT;
// Neighbouring columns on a TB row and neighbouring TB rows, top-left to
// top-left: 165 and 94.
const COLUMN = AGENT_NODE_WIDTH + LAYOUT_NODESEP;
const ROW = AGENT_NODE_HEIGHT + LAYOUT_RANKSEP_TB;
// Float slack on the distance to the curve; the curve is sampled at every
// t = i / 128, which includes every t the layout pass uses.
const PATH_SLACK = 0.01;

// The handles React Flow hands an edge between two laid-out AgentNodes,
// taken at the edges of the layout box.
const handlesFor = (direction, source, target, isSelfLoop) =>
  direction === "TB"
    ? {
        sourceX: source.x + W / 2,
        sourceY: source.y + H,
        targetX: target.x + W / 2,
        targetY: target.y,
        sourcePosition: Position.Bottom,
        isSelfLoop,
      }
    : {
        sourceX: source.x + W,
        sourceY: source.y + H / 2,
        targetX: target.x,
        targetY: target.y + H / 2,
        sourcePosition: Position.Right,
        isSelfLoop,
      };

const boxAround = (x, y, width, height) => ({
  left: x - width / 2,
  right: x + width / 2,
  top: y - height / 2,
  bottom: y + height / 2,
});

const nodeBox = ({ x, y }) => ({
  left: x,
  right: x + W,
  top: y,
  bottom: y + H,
});

// Boxes that only touch do not overlap; the tolerance is sub-pixel.
const overlap = (a, b) =>
  a.left < b.right - LABEL_OVERLAP_TOLERANCE &&
  b.left < a.right - LABEL_OVERLAP_TOLERANCE &&
  a.top < b.bottom - LABEL_OVERLAP_TOLERANCE &&
  b.top < a.bottom - LABEL_OVERLAP_TOLERANCE;

// Distance between two boxes; 0 when they touch or overlap.
const boxGap = (a, b) =>
  Math.hypot(
    Math.max(a.left - b.right, 0, b.left - a.right),
    Math.max(a.top - b.bottom, 0, b.top - a.bottom),
  );

const positionsOf = (flow) =>
  Object.fromEntries(flow.nodes.map((node) => [node.id, node.position]));

const edgeName = (edge) => `${edge.source}->${edge.target}`;

// Every labelled observed edge's chip, as drawn.
const observedChips = (flow, direction) => {
  const at = positionsOf(flow);
  return flow.edges
    .filter((edge) => edge.type === "observedOrder")
    .flatMap((edge) => {
      const label = observedOrderLabel(edge.data.transition_count);
      if (!label) return [];
      const drawn = observedOrderEdgePath({
        ...handlesFor(
          direction,
          at[edge.source],
          at[edge.target],
          edge.source === edge.target,
        ),
        labelPlacement: edge.data.label_placement,
      });
      const width = observedOrderLabelWidth(label);
      return [
        {
          name: `${edgeName(edge)} (${edge.id})`,
          path: drawn.path,
          box: boxAround(
            drawn.labelX,
            drawn.labelY,
            width,
            OBSERVED_LABEL_HEIGHT,
          ),
        },
      ];
    });
};

// Every topology label, where React Flow's default bezier edge puts it.
const topologyLabels = (flow, direction) => {
  const at = positionsOf(flow);
  return flow.edges
    .filter((edge) => edge.type !== "observedOrder")
    .flatMap((edge) => {
      const size = topologyLabelSize(edge);
      if (!size) return [];
      const handles = handlesFor(
        direction,
        at[edge.source],
        at[edge.target],
        false,
      );
      const [, labelX, labelY] = getBezierPath({
        sourceX: handles.sourceX,
        sourceY: handles.sourceY,
        sourcePosition: handles.sourcePosition,
        targetX: handles.targetX,
        targetY: handles.targetY,
        targetPosition: direction === "TB" ? Position.Top : Position.Left,
      });
      return [
        {
          name: edgeName(edge),
          box: boxAround(labelX, labelY, size.width, size.height),
        },
      ];
    });
};

// Splits "M x0,y0 C x1,y1 x2,y2 x3,y3" into its four points.
const cubicPoints = (path) => {
  const match = path.match(
    /^M (\S+),(\S+) C (\S+),(\S+) (\S+),(\S+) (\S+),(\S+)$/,
  );
  if (!match) throw new Error(`Not a single cubic path: ${path}`);
  const n = match.slice(1).map(Number);
  return [
    [n[0], n[1]],
    [n[2], n[3]],
    [n[4], n[5]],
    [n[6], n[7]],
  ];
};

const bezierAt = (values, t) => {
  const s = 1 - t;
  return (
    s * s * s * values[0] +
    3 * s * s * t * values[1] +
    3 * s * t * t * values[2] +
    t * t * t * values[3]
  );
};

// Distance from a box to the nearest sampled point of a cubic; 0 when a
// point lies inside the box or on its border.
const distanceToPath = (path, box) => {
  const points = cubicPoints(path);
  const xs = points.map((point) => point[0]);
  const ys = points.map((point) => point[1]);
  let best = Infinity;
  for (let i = 0; i <= 128; i += 1) {
    const x = bezierAt(xs, i / 128);
    const y = bezierAt(ys, i / 128);
    const dx = Math.max(box.left - x, 0, x - box.right);
    const dy = Math.max(box.top - y, 0, y - box.bottom);
    best = Math.min(best, Math.hypot(dx, dy));
  }
  return best;
};

// Every broken invariant, one readable line each, plus how many chips were
// checked (so an empty problem list is never a vacuous pass).
const labelProblems = (flow, direction) => {
  const chips = observedChips(flow, direction);
  const nodes = flow.nodes.map((node) => ({
    name: node.id,
    box: nodeBox(node.position),
  }));
  const topology = topologyLabels(flow, direction);
  const problems = [];
  chips.forEach((chip, index) => {
    nodes.forEach((node) => {
      if (overlap(chip.box, node.box)) {
        problems.push(`${chip.name} covers node ${node.name}`);
      }
    });
    topology.forEach((label) => {
      if (overlap(chip.box, label.box)) {
        problems.push(`${chip.name} covers topology label ${label.name}`);
      }
    });
    chips.slice(index + 1).forEach((other) => {
      if (overlap(chip.box, other.box)) {
        problems.push(`${chip.name} covers ${other.name}`);
      }
    });
    const gap = distanceToPath(chip.path, chip.box);
    // Further off only when set against a topology label on its own curve.
    const againstOwnLabel = topology.some(
      (label) =>
        boxGap(chip.box, label.box) <= PATH_SLACK &&
        distanceToPath(chip.path, label.box) <= PATH_SLACK,
    );
    if (gap > OBSERVED_LABEL_MAX_PATH_GAP + PATH_SLACK && !againstOwnLabel) {
      problems.push(`${chip.name} sits ${gap}px from its own curve`);
    }
  });
  return { chips: chips.length, problems };
};

const expectClearLabels = (flow, direction) => {
  const { chips, problems } = labelProblems(flow, direction);
  expect(chips).toBeGreaterThan(0);
  expect(problems).toEqual([]);
};

// ---------------------------------------------------------------------------
// Constants and helpers
// ---------------------------------------------------------------------------

describe("label sizes and limits", () => {
  it("pins the chip size model and the placement limits", () => {
    expect({
      OBSERVED_LABEL_CHAR_WIDTH,
      OBSERVED_LABEL_INSET,
      OBSERVED_LABEL_HEIGHT,
      OBSERVED_LABEL_MAX_PATH_GAP,
      LABEL_OVERLAP_TOLERANCE,
    }).toEqual({
      OBSERVED_LABEL_CHAR_WIDTH: 8,
      OBSERVED_LABEL_INSET: 10,
      OBSERVED_LABEL_HEIGHT: 20,
      OBSERVED_LABEL_MAX_PATH_GAP: 12,
      LABEL_OVERLAP_TOLERANCE: 0.01,
    });
  });

  it("sizes a chip from its text, wider for longer counts", () => {
    const labels = ["×2", "×12", "×100", "×1000"];
    expect(labels.map(observedOrderLabelWidth)).toEqual([26, 34, 42, 50]);
  });

  it("sizes a topology label from its text and padding", () => {
    expect(
      topologyLabelSize({
        id: "e-0",
        source: "a",
        target: "b",
        label: "×5",
        labelBgPadding: [3, 2],
      }),
    ).toEqual({ width: 22, height: 20 });
    expect(
      topologyLabelSize({ id: "e-1", source: "a", target: "b" }),
    ).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Hand-placed layouts: one per overlap the default spots produce. Positions
// are top-left corners at dagre's spacing in TB (columns 165 apart, rows 94
// apart, Stop 44 past the last row), so the arithmetic can be checked by
// hand. Each case first shows that the default spots collide, then that the
// placed chips do not.
// ---------------------------------------------------------------------------

const node = (id, x, y) => ({ id, position: { x, y } });

const observed = (source, target, count) => ({
  id: `oe-${source}-${target}`,
  source,
  target,
  type: "observedOrder",
  data: { transition_count: count, is_self_loop: source === target },
});

const topology = (source, target, label) => ({
  id: `e-${source}-${target}`,
  source,
  target,
  type: "default",
  label,
  labelBgPadding: [3, 2],
});

const ROW_1 = 100;
const ROW_2 = ROW_1 + ROW;
const ROW_3 = ROW_2 + ROW;
// Stop under a row of `columns` nodes starting at x = 0, y = `row`.
const stopUnder = (row, columns) =>
  node(
    "__end__",
    ((columns - 1) * COLUMN) / 2,
    row + AGENT_NODE_HEIGHT + STOP_GAP_TB,
  );

const HAND_CASES = [
  [
    "fan-out: one node to two siblings on its row",
    {
      nodes: [
        node("s", 0, 200),
        node("t1", COLUMN, 200),
        node("t2", 2 * COLUMN, 200),
        stopUnder(200, 3),
      ],
      edges: [observed("s", "t1", 12), observed("s", "t2", 12)],
    },
  ],
  [
    "fan-back: one node back to two siblings on its left",
    {
      nodes: [
        node("t2", 0, 200),
        node("t1", COLUMN, 200),
        node("s", 2 * COLUMN, 200),
        stopUnder(200, 3),
      ],
      edges: [observed("s", "t1", 12), observed("s", "t2", 12)],
    },
  ],
  [
    "crossing forward edges between the same two rows",
    {
      nodes: [
        node("a", 0, ROW_1),
        node("b", COLUMN, ROW_1),
        node("c", 0, ROW_2),
        node("d", COLUMN, ROW_2),
      ],
      edges: [observed("a", "d", 12), observed("b", "c", 12)],
    },
  ],
  [
    "a forward edge across two rows, over a node in between",
    {
      nodes: [node("a", 0, ROW_1), node("m", 0, ROW_2), node("b", 0, ROW_3)],
      edges: [observed("a", "b", 12)],
    },
  ],
  [
    "repeated calls both ways between two nodes in one column",
    {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [observed("a", "b", 12), observed("b", "a", 12)],
    },
  ],
  [
    "a back edge up across two rows, past a node in between",
    {
      nodes: [
        node("a", 0, ROW_1),
        node("m", 0, ROW_2),
        node("s", COLUMN, ROW_3),
      ],
      edges: [observed("s", "a", 12)],
    },
  ],
  [
    "a self-loop beside a sibling",
    {
      nodes: [node("a", 0, 200), node("b", COLUMN, 200), stopUnder(200, 2)],
      edges: [observed("a", "a", 12)],
    },
  ],
  [
    "a self-loop and a U from the same node",
    {
      nodes: [node("a", 0, 200), node("b", COLUMN, 200), stopUnder(200, 2)],
      edges: [observed("a", "a", 12), observed("a", "b", 12)],
    },
  ],
  [
    "long labels: a fan-out and a self-loop seen a thousand times",
    {
      nodes: [
        node("s", 0, 200),
        node("t1", COLUMN, 200),
        node("t2", 2 * COLUMN, 200),
        stopUnder(200, 3),
      ],
      edges: [
        observed("s", "t1", 1000),
        observed("s", "t2", 1000),
        observed("t1", "t1", 1000),
      ],
    },
  ],
  [
    "an observed edge on top of a labelled topology edge",
    {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [topology("a", "b", "×5"), observed("a", "b", 12)],
    },
  ],
  [
    "an observed edge on top of a topology label too wide to stand clear of",
    {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [topology("a", "b", "×12"), observed("a", "b", 12)],
    },
  ],
  [
    "a long count on top of a long topology label",
    {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [topology("a", "b", "×100"), observed("a", "b", 1000)],
    },
  ],
];

describe("hand-placed layouts (TB)", () => {
  it.each(HAND_CASES)("%s", (_, flow) => {
    // Today's default spots overlap something in every one of these.
    expect(labelProblems(flow, "TB").problems).not.toEqual([]);

    const placed = withObservedOrderLabelPlacements(flow, "TB");

    expectClearLabels(placed, "TB");
    // Positions never move; only chips do.
    expect(placed.nodes).toBe(flow.nodes);
  });

  it("LR: a self-loop under a sibling stacked above it", () => {
    // LR siblings share a column, 69 px apart; the loop goes over the top.
    const flow = {
      nodes: [node("a", 0, 100), node("above", 0, 100 - H - LAYOUT_NODESEP)],
      edges: [observed("a", "a", 12)],
    };
    expect(labelProblems(flow, "LR").problems).not.toEqual([]);

    expectClearLabels(withObservedOrderLabelPlacements(flow, "LR"), "LR");
  });
});

describe("placeObservedOrderLabels", () => {
  it("leaves the flow untouched when every default spot is clear", () => {
    const flow = {
      nodes: [node("a", 0, 200), node("b", COLUMN, 200), stopUnder(200, 2)],
      edges: [observed("a", "b", 2), observed("b", "a", 2)],
    };

    expect(placeObservedOrderLabels(flow, "TB")).toEqual({});
    expect(withObservedOrderLabelPlacements(flow, "TB")).toBe(flow);
  });

  it("ignores unlabelled edges and edges that are not observed", () => {
    const flow = {
      nodes: [node("a", 0, 200), node("b", COLUMN, 200)],
      edges: [
        observed("a", "a", 1),
        { id: "e-0", source: "a", target: "b", type: "default" },
      ],
    };

    expect(placeObservedOrderLabels(flow, "TB")).toEqual({});
  });

  it("stands a chip clear of a topology label on its curve", () => {
    // a -> b runs straight down x = 70 from y = 144 to y = 194, and the "×5"
    // label covers x 59..81, y 159..179 in the middle. The 15 px left above
    // and below the label cannot hold a 20 px chip, so every spot touching
    // the curve is blocked. The first standoff, at t = 1/2, puts the 34 px
    // chip's centre at x = 70 + 17 + 12 = 99: x 82..116, clear of the label.
    const flow = {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [topology("a", "b", "×5"), observed("a", "b", 12)],
    };

    expect(placeObservedOrderLabels(flow, "TB")).toEqual({
      "oe-a-b": { t: 0.5, dx: 29, dy: 0 },
    });
  });

  it("sets a chip against a topology label too wide to stand clear of", () => {
    // The "×12" label covers x 55..85: 15 px each side of the curve, more
    // than the 12 px standoff, so no spot near the curve is clear. The chip
    // goes against the label's right side at t = 1/2: centre x = 85 + 17.
    const flow = {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [topology("a", "b", "×12"), observed("a", "b", 12)],
    };
    const expected = { "oe-a-b": { t: 0.5, dx: 32, dy: 0 } };

    expect(placeObservedOrderLabels(flow, "TB")).toEqual(expected);
    // The same with the topology edge listed after the observed one.
    const reversed = {
      nodes: [...flow.nodes].reverse(),
      edges: [...flow.edges].reverse(),
    };
    expect(placeObservedOrderLabels(reversed, "TB")).toEqual(expected);
  });

  it("does not throw on a graph too crowded to clear, and keeps offsets bounded", () => {
    // Twelve chips for one short edge cannot all fit in a 50 px gap.
    const flow = {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: Array.from({ length: 12 }, (_, index) => ({
        ...observed("a", "b", 12),
        id: `oe-${index}`,
      })),
    };
    const width = observedOrderLabelWidth("×12");

    const placements = placeObservedOrderLabels(flow, "TB");

    expect(Object.keys(placements).length).toBeGreaterThan(0);
    Object.values(placements).forEach(({ t, dx, dy }) => {
      expect(t).toBeGreaterThan(0);
      expect(t).toBeLessThan(1);
      expect(Math.abs(dx)).toBeLessThanOrEqual(
        width / 2 + OBSERVED_LABEL_MAX_PATH_GAP,
      );
      expect(Math.abs(dy)).toBeLessThanOrEqual(
        OBSERVED_LABEL_HEIGHT / 2 + OBSERVED_LABEL_MAX_PATH_GAP,
      );
    });
  });
});

// ---------------------------------------------------------------------------
// Real layouts: span trees through buildTraceGraph, buildObservedOrderEdges
// and buildFlowData (dagre), then the layout pass, in TB as the trace detail
// panel draws them. Siblings never overlap in time, so every adjacent pair is
// an observed transition, and each tree repeats at least one transition so
// some chips are drawn.
// ---------------------------------------------------------------------------

const traceSpan = (id, name, type, startS, endS, children = []) => ({
  observation_span: {
    id,
    name,
    observation_type: type,
    start_time: new Date(
      Date.UTC(2026, 3, 20, 8) + startS * 1000,
    ).toISOString(),
    end_time: new Date(Date.UTC(2026, 3, 20, 8) + endS * 1000).toISOString(),
    latency_ms: (endS - startS) * 1000,
    span_attributes: {},
  },
  children,
});

// Children of one root, one after another: child i runs from 10i + 1 to
// 10i + 9 seconds. Each step is [type, name] or [type, name, children].
let spanCounter = 0;
const sequentialRoot = (steps) =>
  traceSpan(
    "root",
    "Root",
    "agent",
    0,
    10 * (steps.length + 1),
    steps.map(([type, name, children = []], index) => {
      spanCounter += 1;
      return traceSpan(
        `span${spanCounter}`,
        name,
        type,
        10 * index + 1,
        10 * index + 9,
        children,
      );
    }),
  );

const PLAN = ["chain", "plan"];
const SEARCH = ["tool", "search"];
const FETCH = ["tool", "fetch"];
const ANSWER = ["llm", "answer"];

const repeat = (steps, times) =>
  Array.from({ length: times }, () => steps).flat();

const flowFor = (trace) =>
  withObservedOrderLabelPlacements(
    buildFlowData(
      buildTraceGraph(trace),
      "TB",
      null,
      buildObservedOrderEdges(trace),
    ),
    "TB",
  );

const REAL_CASES = [
  [
    "a fan-out of parallel steps that keeps returning to the planner",
    () => [sequentialRoot(repeat([PLAN, SEARCH, PLAN, FETCH], 2))],
  ],
  [
    "repeated calls between the same two nodes",
    () => [sequentialRoot(repeat([PLAN, SEARCH], 3))],
  ],
  [
    "a tool repeated in a row beside a sibling that also repeats",
    () => [sequentialRoot([SEARCH, SEARCH, SEARCH, ANSWER, ANSWER, ANSWER])],
  ],
  [
    "a long chain whose back edges cross under the row",
    () => [
      sequentialRoot([
        PLAN,
        SEARCH,
        FETCH,
        PLAN,
        FETCH,
        SEARCH,
        PLAN,
        SEARCH,
        FETCH,
      ]),
    ],
  ],
  [
    "steps on different rows through a grouped LLM node",
    () => {
      // Every ChatOpenAI call groups into one node, one row past its deepest
      // parent (prompt_building), so the root's own ChatOpenAI children sit
      // two rows below their siblings: forward edges and back edges both
      // cross the prompt_building row.
      const chat = ["llm", "ChatOpenAI"];
      const input = ["chain", "input_processing"];
      const respond = ["chain", "response_generation"];
      // Step 4 runs from 41 to 49 s; its nested work sits inside that.
      const respondWithWork = [
        ...respond,
        [
          traceSpan("pb", "prompt_building", "chain", 42, 48, [
            traceSpan("llm-nested", "ChatOpenAI", "llm", 43, 47),
          ]),
        ],
      ];
      return [
        sequentialRoot([
          input,
          chat,
          input,
          chat,
          respondWithWork,
          chat,
          respond,
          chat,
        ]),
      ];
    },
  ],
  [
    "long labels: hundreds of repeats and a self-loop",
    () => [
      sequentialRoot([
        ...repeat([PLAN, SEARCH], 120),
        ...repeat([ANSWER], 101),
      ]),
    ],
  ],
];

describe("real layouts through buildFlowData (TB)", () => {
  it.each(REAL_CASES)("%s", (_, makeTrace) => {
    expectClearLabels(flowFor(makeTrace()), "TB");
  });
});

// Deterministic pseudo-random sequential rows (no Math.random in tests).
const makeRng = (seed) => {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 2 ** 32;
  };
};

// 11 to 14 sequential children named from a pool of two or three. With at
// most nine distinct transitions and at least ten adjacent pairs, some
// transition always repeats, so every tree draws at least one chip.
const randomSequentialTrace = (seed) => {
  const rng = makeRng(seed);
  const pool = rng() < 0.5 ? [PLAN, SEARCH] : [PLAN, SEARCH, ANSWER];
  const count = 11 + Math.floor(rng() * 4);
  const steps = Array.from(
    { length: count },
    () => pool[Math.floor(rng() * pool.length)],
  );
  return [sequentialRoot(steps)];
};

describe("random sequential rows through buildFlowData (TB)", () => {
  it.each(Array.from({ length: 8 }, (_, index) => index + 1))(
    "keeps every chip clear in random row #%i",
    (seed) => {
      expectClearLabels(flowFor(randomSequentialTrace(seed)), "TB");
    },
  );
});
