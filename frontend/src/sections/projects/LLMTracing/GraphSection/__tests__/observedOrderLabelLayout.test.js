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
  OBSERVED_LABEL_FALLBACK_CHECKS,
  OBSERVED_LABEL_MAX_PATH_GAP,
  createObservedOrderLabelWork,
  measuredPlacementGeometry,
  placeObservedOrderLabels,
  topologyLabelSize,
  withObservedOrderLabelPlacements,
} from "../observedOrderLabelLayout";

// The "×N" chips of the "As it ran" layer, checked on laid-out graphs. Each
// layout below is drawn the way ObservedOrderEdge draws it: handles on the
// node box edges, the edge's own cubic from observedOrderEdgePath, the chip
// at its label_placement when the layout pass set one, sized by
// observedOrderLabelWidth. Three invariants must hold for every chip:
//   1. it covers no node box (Start and Stop included),
//   2. it covers no other observed chip and no topology label,
//   3. it stays within OBSERVED_LABEL_MAX_PATH_GAP of its own curve, or sits
//      against a topology label that its own curve runs through.
//
// jsdom does no layout. Most cases use the layout model: each node is its
// AGENT_NODE_WIDTH x AGENT_NODE_HEIGHT layout box, as before React Flow has
// measured it. The measured cases pass drawn boxes and handle points of
// other sizes, as AgentGraph does once React Flow has measured the nodes,
// and draw and check the chips against those. Chips are drawn at the
// modelled size either way, as ObservedOrderEdge draws them.

const W = AGENT_NODE_WIDTH;
const H = AGENT_NODE_HEIGHT;
// Neighbouring columns on a TB row and neighbouring TB rows, top-left to
// top-left: 165 and 94.
const COLUMN = AGENT_NODE_WIDTH + LAYOUT_NODESEP;
const ROW = AGENT_NODE_HEIGHT + LAYOUT_RANKSEP_TB;
// Float slack on the distance to the curve; the curve is sampled at every
// t = i / 128, which includes every t the layout pass uses.
const PATH_SLACK = 0.01;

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

// Where each node is drawn, by id: its box, and the points its edges leave
// from (source) and arrive at (target). A node in `measured` is drawn as
// given; any other node is its layout box, with the handles in the middle of
// its bottom and top sides in TB and of its right and left sides in LR.
const drawnNodes = (flow, direction, measured) =>
  new Map(
    flow.nodes.map((node) => {
      const given = measured?.get(node.id);
      if (given) return [node.id, given];
      const { x, y } = node.position;
      const handles =
        direction === "TB"
          ? {
              source: { x: x + W / 2, y: y + H },
              target: { x: x + W / 2, y },
            }
          : {
              source: { x: x + W, y: y + H / 2 },
              target: { x, y: y + H / 2 },
            };
      return [node.id, { rect: nodeBox(node.position), ...handles }];
    }),
  );

// The handles React Flow hands an edge between two drawn nodes.
const handlesFor = (direction, source, target, isSelfLoop) => ({
  sourceX: source.source.x,
  sourceY: source.source.y,
  targetX: target.target.x,
  targetY: target.target.y,
  sourcePosition: direction === "TB" ? Position.Bottom : Position.Right,
  isSelfLoop,
});

const edgeName = (edge) => `${edge.source}->${edge.target}`;

// Every labelled observed edge's chip, as drawn.
const observedChips = (flow, direction, measured) => {
  const at = drawnNodes(flow, direction, measured);
  return flow.edges
    .filter((edge) => edge.type === "observedOrder")
    .flatMap((edge) => {
      const label = observedOrderLabel(edge.data.transition_count);
      if (!label) return [];
      const drawn = observedOrderEdgePath({
        ...handlesFor(
          direction,
          at.get(edge.source),
          at.get(edge.target),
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
const topologyLabels = (flow, direction, measured) => {
  const at = drawnNodes(flow, direction, measured);
  return flow.edges
    .filter((edge) => edge.type !== "observedOrder")
    .flatMap((edge) => {
      const size = topologyLabelSize(edge);
      if (!size) return [];
      const handles = handlesFor(
        direction,
        at.get(edge.source),
        at.get(edge.target),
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
// checked (so an empty problem list is never a vacuous pass). `measured`
// gives drawn boxes and handle points by node id, as in drawnNodes.
const labelProblems = (flow, direction, measured) => {
  const chips = observedChips(flow, direction, measured);
  const at = drawnNodes(flow, direction, measured);
  const nodes = flow.nodes.map((node) => ({
    name: node.id,
    box: at.get(node.id).rect,
  }));
  const topology = topologyLabels(flow, direction, measured);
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

const expectClearLabels = (flow, direction, measured) => {
  const { chips, problems } = labelProblems(flow, direction, measured);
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

  it.each(HAND_CASES)("empty geometry is the layout model: %s", (_, flow) => {
    expect(placeObservedOrderLabels(flow, "TB", new Map())).toEqual(
      placeObservedOrderLabels(flow, "TB"),
    );
  });
});

// ---------------------------------------------------------------------------
// Measured node sizes. AgentNode is as wide and tall as its content and sits
// at the top left of its layout box, so its drawn handles are not where the
// layout box puts them. These cases pass the drawn boxes and handle points,
// as AgentGraph does once React Flow has measured the nodes.
// ---------------------------------------------------------------------------

// A node drawn in TB with its box at (x, y): the source handle in the middle
// of the bottom side, the target handle in the middle of the top side.
const measuredNode = (x, y, width, height) => ({
  rect: { left: x, right: x + width, top: y, bottom: y + height },
  source: { x: x + width / 2, y: y + height },
  target: { x: x + width / 2, y },
});

const crossingFlow = () => ({
  nodes: [
    node("a", 0, ROW_1),
    node("b", COLUMN, ROW_1),
    node("c", 0, ROW_2),
    node("d", COLUMN, ROW_2),
  ],
  edges: [observed("a", "d", 12), observed("b", "c", 12)],
});

// b drawn 80 px wide and d 160 px wide: their handles sit at x = 205 and
// x = 245, where the layout boxes put both at x = 235.
const CROSSING_MEASURED = new Map([
  ["a", measuredNode(0, ROW_1, W, H)],
  ["b", measuredNode(COLUMN, ROW_1, 80, H)],
  ["c", measuredNode(0, ROW_2, W, H)],
  ["d", measuredNode(COLUMN, ROW_2, 160, H)],
]);

describe("measured node sizes (TB)", () => {
  it("crossing forward edges between nodes of different widths", () => {
    const flow = crossingFlow();

    // Placed against the layout boxes, the chips are clear there but
    // collide once drawn between the measured nodes.
    const modelPlaced = withObservedOrderLabelPlacements(flow, "TB");
    expect(labelProblems(modelPlaced, "TB").problems).toEqual([]);
    expect(
      labelProblems(modelPlaced, "TB", CROSSING_MEASURED).problems,
    ).not.toEqual([]);

    // Placed against the measured nodes, they are clear when drawn there.
    // a -> d keeps its default spot at x = (70 + 245) / 2 = 157.5, covering
    // x 140.5..174.5. b -> c's default, at x = (205 + 70) / 2 = 137.5,
    // overlaps it; the first clear spot is the chip pushed left of that same
    // point, covering x 103.5..137.5.
    expect(placeObservedOrderLabels(flow, "TB", CROSSING_MEASURED)).toEqual({
      "oe-b-c": { t: 0.5, dx: -17, dy: 0 },
    });
    expectClearLabels(
      withObservedOrderLabelPlacements(flow, "TB", CROSSING_MEASURED),
      "TB",
      CROSSING_MEASURED,
    );
  });

  it("a self-loop beside a sibling stays put when its node is drawn narrower", () => {
    // In its 140 px layout box, a's loop is furthest out at x = 70 + 90 =
    // 160, so the chip there (x 143..177) runs into b at x = 165. Drawn 90 px
    // wide, a's handles sit at x = 45, and the chip (x 118..152) fits
    // between a and b.
    const flow = {
      nodes: [node("a", 0, 200), node("b", COLUMN, 200), stopUnder(200, 2)],
      edges: [observed("a", "a", 12)],
    };
    const measured = new Map([
      ["a", measuredNode(0, 200, 90, H)],
      ["b", measuredNode(COLUMN, 200, 90, H)],
    ]);

    expect(placeObservedOrderLabels(flow, "TB")).not.toEqual({});
    expect(labelProblems(flow, "TB", measured).problems).toEqual([]);
    expect(placeObservedOrderLabels(flow, "TB", measured)).toEqual({});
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

// ---------------------------------------------------------------------------
// Measured geometry from what AgentGraph holds once React Flow has measured
// the nodes: position and size from the nodes state, handle boxes from React
// Flow's internal node.
// ---------------------------------------------------------------------------

// AgentNode's handles are 1 px boxes centred on the middle of a side.
const tbHandleBoxes = (width, height) => ({
  source: [
    {
      position: "bottom",
      x: width / 2 - 0.5,
      y: height - 0.5,
      width: 1,
      height: 1,
    },
  ],
  target: [
    { position: "top", x: width / 2 - 0.5, y: -0.5, width: 1, height: 1 },
  ],
});

describe("measuredPlacementGeometry", () => {
  it("is null until every node has a measured size", () => {
    const at = { x: 0, y: 0 };
    expect(measuredPlacementGeometry([], "TB")).toBeNull();
    expect(
      measuredPlacementGeometry([{ id: "a", position: at }], "TB"),
    ).toBeNull();
    expect(
      measuredPlacementGeometry(
        [{ id: "a", position: at, measured: { width: 90, height: 0 } }],
        "TB",
      ),
    ).toBeNull();
    expect(
      measuredPlacementGeometry(
        [
          { id: "a", position: at, measured: { width: 90, height: 40 } },
          { id: "b", position: { x: 165, y: 0 } },
        ],
        "TB",
      ),
    ).toBeNull();
  });

  it("takes the box from the position and size, the handle points from the handle boxes", () => {
    const tb = measuredPlacementGeometry(
      [
        {
          id: "a",
          position: { x: 10, y: 100 },
          measured: { width: 90, height: 40 },
          handleBounds: tbHandleBoxes(90, 40),
        },
      ],
      "TB",
    );
    // React Flow ends an edge on the middle of the handle box's outer side.
    expect(tb.get("a")).toEqual({
      rect: { left: 10, right: 100, top: 100, bottom: 140 },
      source: { x: 55, y: 140.5 },
      target: { x: 55, y: 99.5 },
    });

    const lr = measuredPlacementGeometry(
      [
        {
          id: "a",
          position: { x: 10, y: 100 },
          measured: { width: 90, height: 40 },
          handleBounds: {
            source: [
              { position: "right", x: 89.5, y: 19.5, width: 1, height: 1 },
            ],
            target: [
              { position: "left", x: -0.5, y: 19.5, width: 1, height: 1 },
            ],
          },
        },
      ],
      "LR",
    );
    expect(lr.get("a")).toEqual({
      rect: { left: 10, right: 100, top: 100, bottom: 140 },
      source: { x: 100.5, y: 120 },
      target: { x: 9.5, y: 120 },
    });
  });

  it("uses the middle of the box sides for a node without handle boxes", () => {
    // The crossing case, measured without handle boxes, places the chips as
    // with handles given in the middle of the sides.
    const flow = crossingFlow();
    const geometry = measuredPlacementGeometry(
      flow.nodes.map((entry) => ({
        id: entry.id,
        position: entry.position,
        measured: {
          width: CROSSING_MEASURED.get(entry.id).rect.right - entry.position.x,
          height: H,
        },
      })),
      "TB",
    );

    expect(geometry.get("b").source).toBeUndefined();
    expect(placeObservedOrderLabels(flow, "TB", geometry)).toEqual({
      "oe-b-c": { t: 0.5, dx: -17, dy: 0 },
    });
  });
});

// ---------------------------------------------------------------------------
// Work. Each default spot is checked first against a grid of the obstacles;
// other spots are built only for a chip whose default is taken.
// ---------------------------------------------------------------------------

describe("placement work", () => {
  it("checks only the default spot of each chip when every default is clear", () => {
    // The pair from "leaves the flow untouched when every default spot is
    // clear", 250 times, four columns apart so no pair reaches another: 500
    // chips, every default clear.
    const nodes = [];
    const edges = [];
    for (let k = 0; k < 250; k += 1) {
      const x = 4 * COLUMN * k;
      nodes.push(node(`a${k}`, x, 200), node(`b${k}`, x + COLUMN, 200));
      edges.push(observed(`a${k}`, `b${k}`, 2), observed(`b${k}`, `a${k}`, 2));
    }
    const flow = { nodes, edges };
    const work = createObservedOrderLabelWork();

    expect(placeObservedOrderLabels(flow, "TB", null, work)).toEqual({});

    // One spot per chip, one lookup in each grid per chip. A 26 x 20 chip
    // covers at most 2 x 2 cells. Only the pair's own two nodes can share a
    // cell with a chip, and the pair's two chips are 87 px apart, more than
    // a cell, so they never share one.
    expect(work).toMatchObject({
      chips: 500,
      defaultClear: 500,
      candidates: 500,
      queries: 1000,
    });
    expect(work.cellVisits).toBeLessThanOrEqual(8 * 500);
    expect(work.obstacleChecks).toBeLessThanOrEqual(2 * 500);
  });

  it("builds spots past the default for a blocked chip one point of the curve at a time", () => {
    // The chip from "stands a chip clear of a topology label on its curve":
    // the default and all 31 x 9 touching spots are blocked, and the first
    // standoff spot at t = 1/2 is clear. Spots are built one point of the
    // curve at a time, so the 12 standoff spots at t = 1/2 are built, and
    // none after them.
    const flow = {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: [topology("a", "b", "×5"), observed("a", "b", 12)],
    };
    const work = createObservedOrderLabelWork();

    expect(placeObservedOrderLabels(flow, "TB", null, work)).toEqual({
      "oe-a-b": { t: 0.5, dx: 29, dy: 0 },
    });
    expect(work).toMatchObject({
      chips: 1,
      defaultClear: 0,
      candidates: 1 + 31 * 9 + 12,
    });
  });

  it("pins spots, lookups and obstacle checks when every default is blocked", () => {
    // The chip from "stands a chip clear of a topology label on its curve",
    // 200 times, four columns apart so no pair reaches another. Every
    // default is blocked by its own pair's "×5" label, and each chip builds
    // the same spots as in the case above before it is placed.
    const pairs = 200;
    const nodes = [];
    const edges = [];
    for (let k = 0; k < pairs; k += 1) {
      const x = 4 * COLUMN * k;
      nodes.push(node(`a${k}`, x, ROW_1), node(`b${k}`, x, ROW_2));
      edges.push(
        topology(`a${k}`, `b${k}`, "×5"),
        observed(`a${k}`, `b${k}`, 12),
      );
    }
    const flow = { nodes, edges };
    const work = createObservedOrderLabelWork();

    const placements = placeObservedOrderLabels(flow, "TB", null, work);

    expect(Object.values(placements)).toEqual(
      Array.from({ length: pairs }, () => ({ t: 0.5, dx: 29, dy: 0 })),
    );
    const spotsPerChip = 1 + 31 * 9 + 12;
    expect(work).toMatchObject({
      chips: pairs,
      defaultClear: 0,
      fallbacks: 0,
      candidates: pairs * spotsPerChip,
      // One lookup in the fixed rects for every spot built, and one in the
      // placed chips for the spot taken. Every spot before it is blocked, so
      // it never reaches the placed chips.
      queries: pairs * (spotsPerChip + 1),
    });
    // Every spot lies within x + 24..x + 116 of its pair, so only the pair's
    // two nodes and its label share a cell with it, and no chip of another
    // pair does: each lookup reads at most three rects.
    expect(work.obstacleChecks).toBeLessThanOrEqual(3 * pairs * spotsPerChip);
    expect(work.cellVisits).toBeLessThanOrEqual(4 * work.queries);
  });

  it("reads at most OBSERVED_LABEL_FALLBACK_CHECKS rects for each chip the fallback places", () => {
    // Twenty-four chips for one short edge: only a few fit in the 50 px gap,
    // so the rest are placed by the least-overlap fallback.
    const flow = {
      nodes: [node("a", 0, ROW_1), node("b", 0, ROW_2)],
      edges: Array.from({ length: 24 }, (_, index) => ({
        ...observed("a", "b", 12),
        id: `oe-${index}`,
      })),
    };
    const work = createObservedOrderLabelWork();

    placeObservedOrderLabels(flow, "TB", null, work);

    expect(work.chips).toBe(24);
    expect(work.fallbacks).toBeGreaterThan(0);
    expect(work.fallbackChecks).toBeGreaterThan(0);
    expect(work.fallbackChecks).toBeLessThanOrEqual(
      work.fallbacks * OBSERVED_LABEL_FALLBACK_CHECKS,
    );
  });

  it("keeps the best spot fully added up when a chip runs out of fallback checks, and places the chips after it", () => {
    // a -> b runs straight down x = 70 from y = 144 to y = 194, as in "stands
    // a chip clear of a topology label on its curve", with `fillers` nodes
    // stacked on the gap between a and b at y 144..188. The 6 px left above b
    // cannot hold a 20 px chip, so every one of the chip's spots covers a
    // node: 1 + 31 x 9 touching + 31 x 12 standoff, and no last resort, as
    // no topology label lies on its curve. The fallback places it.
    //
    // Its default spot, x 53..87, y 159..179, lies in two cells, which hold
    // a and every filler; each filler covers the whole spot. The fallback
    // adds the default up in full, fillers + 1 rects, within the budget. The
    // next spot, t = 1/2 with no offset, is the same rect: to be turned down
    // it has to read every filler again, and twice fillers + 1 is past the
    // budget. So the budget runs out part way through it, and the chip keeps
    // the default, the best spot fully added up, not that second spot, whose
    // overlap so far is smaller.
    //
    // c -> d, four columns over, is the chip from "stands a chip clear of a
    // topology label on its curve", placed after it.
    const fillers = Math.floor((3 * OBSERVED_LABEL_FALLBACK_CHECKS) / 4);
    expect(fillers + 1).toBeLessThan(OBSERVED_LABEL_FALLBACK_CHECKS);
    expect(2 * (fillers + 1)).toBeGreaterThan(OBSERVED_LABEL_FALLBACK_CHECKS);
    const x = 4 * COLUMN;
    const flow = {
      nodes: [
        node("a", 0, ROW_1),
        node("b", 0, ROW_2),
        ...Array.from({ length: fillers }, (_, index) =>
          node(`f${index}`, 0, ROW_1 + H),
        ),
        node("c", x, ROW_1),
        node("d", x, ROW_2),
      ],
      edges: [
        observed("a", "b", 12),
        topology("c", "d", "×5"),
        observed("c", "d", 12),
      ],
    };
    const work = createObservedOrderLabelWork();

    // a -> b keeps its default spot, so it has no placement; c -> d is moved
    // as when it is alone.
    expect(placeObservedOrderLabels(flow, "TB", null, work)).toEqual({
      "oe-c-d": { t: 0.5, dx: 29, dy: 0 },
    });
    expect(work).toMatchObject({
      chips: 2,
      defaultClear: 0,
      candidates: 1 + 31 * 9 + 31 * 12 + (1 + 31 * 9 + 12),
      fallbacks: 1,
      // A chip that adds up all of its spots within the budget reads fewer
      // rects than this: reading exactly this many means the budget ran out.
      fallbackChecks: OBSERVED_LABEL_FALLBACK_CHECKS,
    });
  });

  it("stops each lookup early: pins obstacle checks below reading every rect", () => {
    // a -> b runs straight down x = 70 from y = 144 to y = 194, under two
    // drawn nodes g1 and g2, listed first, that both cover the whole graph.
    // Every one of the chip's spots (1 + 31 x 9 touching + 31 x 12 standoff;
    // no topology label, so no last resort) lies inside both, so all are
    // blocked and the fallback places the chip.
    //   - Building a spot only asks whether it is taken. g1 is the first rect
    //     in every cell and overlaps it, so the lookup reads 1 rect.
    //   - The fallback adds up the default spot (x 53..87, y 159..179) in
    //     full: g1, g2 and a, which shares its two cells (b does not). Every
    //     later spot overlaps g1 and g2 by its whole area, as the default
    //     does, so it stops at g2, once it has reached the default's overlap:
    //     2 rects, and the chip keeps its default.
    // Every spot's corners are exact binary fractions (t = i / 32, integer
    // control points and offsets), so the overlaps compare exactly.
    const cover = { left: -1000, right: 1000, top: -1000, bottom: 1000 };
    const geometry = new Map([
      ["g1", { rect: cover }],
      ["g2", { rect: cover }],
    ]);
    const flow = {
      nodes: [
        node("g1", 0, 0),
        node("g2", 0, 0),
        node("a", 0, ROW_1),
        node("b", 0, ROW_2),
      ],
      edges: [observed("a", "b", 12)],
    };
    const work = createObservedOrderLabelWork();

    expect(placeObservedOrderLabels(flow, "TB", geometry, work)).toEqual({});

    const spots = 1 + 31 * 9 + 31 * 12;
    const fallbackChecks = 3 + 2 * (spots - 1);
    expect(work).toMatchObject({
      chips: 1,
      defaultClear: 0,
      candidates: spots,
      fallbacks: 1,
      // One lookup in the fixed rects for every spot built, one in the
      // topology labels at each of the 31 points the last resort tries, one
      // in the fixed rects for every spot the fallback adds up, and one in
      // the placed chips for the default, the only spot that was the best
      // so far when added up.
      queries: spots + 31 + spots + 1,
      fallbackChecks,
      obstacleChecks: spots + fallbackChecks,
    });
    // Read in full, each of those fixed-rect lookups would read g1 and g2,
    // and the two of them for the default rect (the default, and the spot
    // at t = 1/2 with no offset) would read a as well.
    const readingEveryRect = 2 * spots + 2 * spots + 2;
    expect(work.obstacleChecks).toBeLessThan(readingEveryRect);
  });

  it("stays within the stated bound on a 999-span trace", () => {
    // A root and 998 children: 499 distinct steps run twice in the same
    // order. Each of the 498 transitions between neighbouring steps is seen
    // twice, so it draws a "×2" chip; the wrap-around is seen once.
    const steps = Array.from({ length: 499 }, (_, index) => [
      "tool",
      `step${index}`,
    ]);
    const trace = [sequentialRoot([...steps, ...steps])];
    const flow = buildFlowData(
      buildTraceGraph(trace),
      "TB",
      null,
      buildObservedOrderEdges(trace),
    );
    const work = createObservedOrderLabelWork();

    placeObservedOrderLabels(flow, "TB", null, work);

    expect(work.chips).toBe(498);
    // The 499 steps sit on one row, a node and the node gap (165 px) apart,
    // and each chip is a U from one step to the next, its default spot
    // beside its own source. That spot is kept below the source node, and
    // the U stays short of Stop (OBSERVED_TB_ARC_ROOM). The "×2" topology
    // labels sit above the row, halfway between the root and each step, and
    // the edges into Stop are seen once, so they have none. The next chip is
    // 165 px along. So every default is clear, and each chip costs that one
    // spot and one lookup in each grid.
    expect(work).toMatchObject({
      defaultClear: work.chips,
      candidates: work.chips,
      queries: 2 * work.chips,
      fallbacks: 0,
      fallbackChecks: 0,
    });
    // A lookup for a "×2" chip (26 x 20) reads the rects in at most 2 x 2
    // cells, 128 px across at most. Those cells can hold at most two row
    // nodes (140 px wide, 165 px apart), two "×2" labels (22 px wide, 82.5 px
    // apart) and Stop, and no other chip, as the next one starts 165 px
    // along. So each chip reads at most five rects.
    expect(work.cellVisits).toBeLessThanOrEqual(4 * work.queries);
    expect(work.obstacleChecks).toBeLessThanOrEqual(5 * work.chips);
  });
});
