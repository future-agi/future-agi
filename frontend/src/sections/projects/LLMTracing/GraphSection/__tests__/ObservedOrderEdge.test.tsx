import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CSSProperties, ReactNode } from "react";
import { Position } from "@xyflow/react";
import { render, screen, within } from "src/utils/test-utils";
import ObservedOrderEdge from "../ObservedOrderEdge";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  LAYOUT_NODESEP,
  LAYOUT_RANKSEP_LR,
  LAYOUT_RANKSEP_TB,
  SENTINEL_HEIGHT,
  SENTINEL_WIDTH,
  STOP_GAP_LR,
  STOP_GAP_TB,
} from "../agentGraphLayout";
import {
  OBSERVED_ARC_CLEARANCE,
  OBSERVED_FORWARD_MIN_CURVE,
  OBSERVED_LABEL_HEIGHT,
  OBSERVED_LABEL_WIDTH,
  OBSERVED_LOOP_REACH,
  OBSERVED_LOOP_SPREAD,
  OBSERVED_LR_ARC_DEPTH,
  OBSERVED_LR_ARC_ROOM,
  OBSERVED_LR_BACK_ARC_DEPTH,
  OBSERVED_MIN_GAP,
  OBSERVED_NODE_HEIGHT,
  OBSERVED_NODE_WIDTH,
  OBSERVED_TB_ARC_DEPTH,
  OBSERVED_TB_ARC_ROOM,
  OBSERVED_TB_BACK_ARC_DEPTH,
  observedOrderEdgeCurve,
  observedOrderEdgePath,
  observedOrderLabel,
  observedOrderLabelWidth,
  pointOnObservedOrderCurve,
  type ObservedOrderLabelPlacement,
  type ObservedOrderPath,
} from "../observedOrderEdgePath";

// TH-11549: "As it ran" observed-order edge. AgentGraph.test.jsx covers the
// flow data (type "observedOrder", data fields, dimming); this file covers
// the DOM testids, the "×N" label and the self-loop arc geometry.

// The props the BaseEdge stub records.
type BaseEdgeStubProps = {
  id?: string;
  path: string;
  markerEnd?: string;
  style?: CSSProperties;
};

const mocks = vi.hoisted(() => ({
  baseEdgeProps: vi.fn<(props: BaseEdgeStubProps) => void>(),
}));

// Same pattern as AnimatedEdge.test.jsx: React Flow does not draw edges in
// jsdom, so BaseEdge becomes a plain <path> and EdgeLabelRenderer renders its
// children in place. Everything else (Position, MarkerType...) stays real.
vi.mock("@xyflow/react", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@xyflow/react")>()),
  BaseEdge: (props: BaseEdgeStubProps) => {
    mocks.baseEdgeProps(props);
    return (
      <path
        data-testid="observed-order-edge-path"
        d={props.path}
        markerEnd={props.markerEnd}
      />
    );
  },
  EdgeLabelRenderer: ({ children }: { children?: ReactNode }) => (
    <>{children}</>
  ),
}));

const TIMES = "×";

// Splits "M x0,y0 C x1,y1 x2,y2 x3,y3" into its four points.
const cubicPoints = (path: string): Array<[number, number]> => {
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

const samePoint = (a: [number, number], b: [number, number]) =>
  a[0] === b[0] && a[1] === b[1];

// A cubic's coordinate along one axis at t.
const bezierAt = (values: number[], t: number) => {
  const s = 1 - t;
  return (
    s * s * s * values[0] +
    3 * s * s * t * values[1] +
    3 * s * t * t * values[2] +
    t * t * t * values[3]
  );
};

// How far the curve reaches past its source handle along one axis (1 = down
// in TB, 0 = right in LR). The samples include t = 1/2, where a level U is
// deepest.
const deepestReach = (path: string, axis: number) => {
  const values = cubicPoints(path).map((point) => point[axis]);
  const samples = Array.from({ length: 65 }, (_, i) => i / 64);
  return Math.max(...samples.map((t) => bezierAt(values, t) - values[0]));
};

// What a U takes of the room past its row: its deepest point, then half a
// label along the bend (its height in TB, its width in LR), then the
// clearance.
const usedRoomTB = (path: string) =>
  deepestReach(path, 1) + OBSERVED_LABEL_HEIGHT / 2 + OBSERVED_ARC_CLEARANCE;
const usedRoomLR = (path: string) =>
  deepestReach(path, 0) + OBSERVED_LABEL_WIDTH / 2 + OBSERVED_ARC_CLEARANCE;

type LabelBox = { left: number; right: number; top: number; bottom: number };

// The "×N" chip centred on the label point.
const labelBox = ({ labelX, labelY }: ObservedOrderPath): LabelBox => ({
  left: labelX - OBSERVED_LABEL_WIDTH / 2,
  right: labelX + OBSERVED_LABEL_WIDTH / 2,
  top: labelY - OBSERVED_LABEL_HEIGHT / 2,
  bottom: labelY + OBSERVED_LABEL_HEIGHT / 2,
});

const boxesIntersect = (a: LabelBox, b: LabelBox) =>
  a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;

// The smallest distance between the positions of two neighbours on one rank.
// buildFlowData positions are box centres (AgentGraph.jsx:747-756), so this
// is one node box plus the smallest node spacing (LAYOUT_NODESEP, 25 px,
// agentGraphLayout.ts:14): 140 + 25 = 165 px across a TB row and 44 + 25 =
// 69 px down an LR column. LR columns use that spacing; TB rows use
// LAYOUT_NODESEP_TB (60 px, :15), so TB siblings sit at least 200 px apart
// and 165 px is a lower bound there.
const MIN_SIBLING_SPACING_TB = AGENT_NODE_WIDTH + LAYOUT_NODESEP;
const MIN_SIBLING_SPACING_LR = AGENT_NODE_HEIGHT + LAYOUT_NODESEP;

// Centre-to-centre distance of neighbouring ranks: 94 px down a TB graph,
// 220 px across an LR graph.
const RANK_STEP_TB = AGENT_NODE_HEIGHT + LAYOUT_RANKSEP_TB;
const RANK_STEP_LR = AGENT_NODE_WIDTH + LAYOUT_RANKSEP_LR;

// The layout box of an AgentNode centred on (x, y).
const nodeBox = (x: number, y: number): LabelBox => ({
  left: x - AGENT_NODE_WIDTH / 2,
  right: x + AGENT_NODE_WIDTH / 2,
  top: y - AGENT_NODE_HEIGHT / 2,
  bottom: y + AGENT_NODE_HEIGHT / 2,
});

// Whether an edge's "×N" chip stays off a node's layout box.
const labelClears = (edge: ObservedOrderPath, node: LabelBox) =>
  !boxesIntersect(labelBox(edge), node);

// A->B and B->A between two siblings `spacing` apart on one TB row: bottom
// handle (row y 100..144) into the other node's top handle.
const tbSiblingPair = (spacing: number) => {
  const a = 100;
  const b = a + spacing;
  const edge = (sourceX: number, targetX: number) =>
    observedOrderEdgePath({
      sourceX,
      sourceY: 100 + AGENT_NODE_HEIGHT,
      targetX,
      targetY: 100,
      sourcePosition: Position.Bottom,
      isSelfLoop: false,
    });
  return {
    forward: edge(a, b),
    back: edge(b, a),
    handle: 100 + AGENT_NODE_HEIGHT,
  };
};

// A->B and B->A between two siblings `spacing` apart in one LR column: right
// handle (column x 100..240) into the other node's left handle.
const lrSiblingPair = (spacing: number) => {
  const a = 100;
  const b = a + spacing;
  const edge = (sourceY: number, targetY: number) =>
    observedOrderEdgePath({
      sourceX: 100 + AGENT_NODE_WIDTH,
      sourceY,
      targetX: 100,
      targetY,
      sourcePosition: Position.Right,
      isSelfLoop: false,
    });
  return {
    forward: edge(a, b),
    back: edge(b, a),
    handle: 100 + AGENT_NODE_WIDTH,
  };
};

// ---------------------------------------------------------------------------
// Pure geometry
// ---------------------------------------------------------------------------

describe("observedOrderEdgePath constants", () => {
  it("pins the layout constants the arcs are sized against", () => {
    expect({
      OBSERVED_LOOP_REACH,
      OBSERVED_LOOP_SPREAD,
      OBSERVED_NODE_WIDTH,
      OBSERVED_NODE_HEIGHT,
      OBSERVED_MIN_GAP,
      OBSERVED_FORWARD_MIN_CURVE,
      OBSERVED_LABEL_HEIGHT,
      OBSERVED_LABEL_WIDTH,
      OBSERVED_ARC_CLEARANCE,
      OBSERVED_TB_ARC_ROOM,
      OBSERVED_LR_ARC_ROOM,
      OBSERVED_TB_ARC_DEPTH,
      OBSERVED_TB_BACK_ARC_DEPTH,
      OBSERVED_LR_ARC_DEPTH,
      OBSERVED_LR_BACK_ARC_DEPTH,
    }).toEqual({
      OBSERVED_LOOP_REACH: 120,
      OBSERVED_LOOP_SPREAD: 36,
      OBSERVED_NODE_WIDTH: 140,
      OBSERVED_NODE_HEIGHT: 44,
      OBSERVED_MIN_GAP: 8,
      OBSERVED_FORWARD_MIN_CURVE: 24,
      OBSERVED_LABEL_HEIGHT: 20,
      OBSERVED_LABEL_WIDTH: 30,
      OBSERVED_ARC_CLEARANCE: 4,
      OBSERVED_TB_ARC_ROOM: 44,
      OBSERVED_LR_ARC_ROOM: 35,
      OBSERVED_TB_ARC_DEPTH: 18,
      OBSERVED_TB_BACK_ARC_DEPTH: 36,
      OBSERVED_LR_ARC_DEPTH: 10,
      OBSERVED_LR_BACK_ARC_DEPTH: 20,
    });
  });

  it("takes the node box and the room past a rank from the Agent Graph layout", () => {
    expect(OBSERVED_NODE_WIDTH).toBe(AGENT_NODE_WIDTH);
    expect(OBSERVED_NODE_HEIGHT).toBe(AGENT_NODE_HEIGHT);
    // The gap an earlier corner-based placement left before Stop. Stop is now
    // drawn centred, a full ranksep past the last rank, so this is a lower
    // bound that keeps the arcs' shape.
    expect(STOP_GAP_TB).toBe(
      LAYOUT_RANKSEP_TB + SENTINEL_HEIGHT / 2 - AGENT_NODE_HEIGHT / 2,
    );
    expect(STOP_GAP_LR).toBe(
      LAYOUT_RANKSEP_LR + SENTINEL_WIDTH / 2 - AGENT_NODE_WIDTH / 2,
    );
    expect(OBSERVED_TB_ARC_ROOM).toBe(Math.min(STOP_GAP_TB, LAYOUT_RANKSEP_TB));
    expect(OBSERVED_LR_ARC_ROOM).toBe(Math.min(STOP_GAP_LR, LAYOUT_RANKSEP_LR));
  });
});

describe("same-rank U arcs stay inside the room past the row", () => {
  // Deepest point of the curve plus half a label (along the bend) plus the
  // clearance must stop short of the Stop pill and of the next rank.
  it.each([
    ["at the minimum spacing", MIN_SIBLING_SPACING_TB],
    ["at a wider spacing", 2 * MIN_SIBLING_SPACING_TB],
  ])("TB, both directions, %s", (_, spacing) => {
    const { forward, back, handle } = tbSiblingPair(spacing);
    [forward, back].forEach((edge) => {
      expect(usedRoomTB(edge.path)).toBeLessThan(OBSERVED_TB_ARC_ROOM);
      // The label box itself, wherever it sits on the curve.
      const labelReach = labelBox(edge).bottom - handle;
      expect(labelReach + OBSERVED_ARC_CLEARANCE).toBeLessThan(
        OBSERVED_TB_ARC_ROOM,
      );
    });
  });

  it.each([
    ["at the minimum spacing", MIN_SIBLING_SPACING_LR],
    ["at a wider spacing", 2 * MIN_SIBLING_SPACING_LR],
  ])("LR, both directions, %s", (_, spacing) => {
    const { forward, back, handle } = lrSiblingPair(spacing);
    [forward, back].forEach((edge) => {
      expect(usedRoomLR(edge.path)).toBeLessThan(OBSERVED_LR_ARC_ROOM);
      // The label box itself, wherever it sits on the curve.
      const labelReach = labelBox(edge).right - handle;
      expect(labelReach + OBSERVED_ARC_CLEARANCE).toBeLessThan(
        OBSERVED_LR_ARC_ROOM,
      );
    });
  });

  it("TB: an upward U stays inside the room below its source row", () => {
    [
      { sourceX: 100, targetX: 300 },
      { sourceX: 300, targetX: 100 },
    ].forEach(({ sourceX, targetX }) => {
      const { path } = observedOrderEdgePath({
        sourceX,
        sourceY: 300,
        targetX,
        targetY: 100,
        sourcePosition: Position.Bottom,
        isSelfLoop: false,
      });
      expect(usedRoomTB(path)).toBeLessThan(OBSERVED_TB_ARC_ROOM);
    });
  });
});

describe("A->B and B->A between siblings: distinct curves, apart labels", () => {
  // Axis 1 measures the bend down in TB, axis 0 to the right in LR.
  it.each([
    ["TB at the minimum spacing", tbSiblingPair(MIN_SIBLING_SPACING_TB), 1],
    ["TB at a wider spacing", tbSiblingPair(2 * MIN_SIBLING_SPACING_TB), 1],
    ["LR at the minimum spacing", lrSiblingPair(MIN_SIBLING_SPACING_LR), 0],
    ["LR at a wider spacing", lrSiblingPair(2 * MIN_SIBLING_SPACING_LR), 0],
  ])("%s", (_, { forward, back }, axis) => {
    // The edge running back across the row bends further out.
    expect(deepestReach(back.path, axis)).toBeGreaterThan(
      deepestReach(forward.path, axis),
    );
    expect(boxesIntersect(labelBox(forward), labelBox(back))).toBe(false);
  });
});

describe("U labels stay off the source node and the target node", () => {
  it.each([
    ["at the minimum spacing", MIN_SIBLING_SPACING_TB],
    ["at a wider spacing", 2 * MIN_SIBLING_SPACING_TB],
  ])("TB same row, both directions, %s", (_, spacing) => {
    const { forward, back, handle } = tbSiblingPair(spacing);
    const y = handle - AGENT_NODE_HEIGHT / 2;
    const nodes = [nodeBox(100, y), nodeBox(100 + spacing, y)];
    [forward, back].forEach((edge) => {
      nodes.forEach((node) => expect(labelClears(edge, node)).toBe(true));
    });
  });

  it.each([
    ["at the minimum spacing", MIN_SIBLING_SPACING_LR],
    ["at a wider spacing", 2 * MIN_SIBLING_SPACING_LR],
  ])("LR same column, both directions, %s", (_, spacing) => {
    const { forward, back, handle } = lrSiblingPair(spacing);
    const x = handle - AGENT_NODE_WIDTH / 2;
    const nodes = [nodeBox(x, 100), nodeBox(x, 100 + spacing)];
    [forward, back].forEach((edge) => {
      nodes.forEach((node) => expect(labelClears(edge, node)).toBe(true));
    });
  });

  it.each([
    ["right", MIN_SIBLING_SPACING_TB],
    ["left", -MIN_SIBLING_SPACING_TB],
    ["far right", 2 * MIN_SIBLING_SPACING_TB],
    ["far left", -2 * MIN_SIBLING_SPACING_TB],
  ])("TB up to the rank above, to the %s", (_, dx) => {
    const source = nodeBox(100, 300);
    const target = nodeBox(100 + dx, 300 - RANK_STEP_TB);
    const edge = observedOrderEdgePath({
      sourceX: 100,
      sourceY: source.bottom,
      targetX: 100 + dx,
      targetY: target.top,
      sourcePosition: Position.Bottom,
      isSelfLoop: false,
    });
    expect(labelClears(edge, source)).toBe(true);
    expect(labelClears(edge, target)).toBe(true);
  });

  it.each([
    ["level", 0],
    ["lower", MIN_SIBLING_SPACING_LR],
    ["higher", -MIN_SIBLING_SPACING_LR],
  ])("LR back to the column before, target %s", (_, dy) => {
    const source = nodeBox(400, 100);
    const target = nodeBox(400 - RANK_STEP_LR, 100 + dy);
    const edge = observedOrderEdgePath({
      sourceX: source.right,
      sourceY: 100,
      targetX: target.left,
      targetY: 100 + dy,
      sourcePosition: Position.Right,
      isSelfLoop: false,
    });
    expect(labelClears(edge, source)).toBe(true);
    expect(labelClears(edge, target)).toBe(true);
  });
});

describe("observedOrderLabel", () => {
  it("returns null for a single transition", () => {
    expect(observedOrderLabel(1)).toBeNull();
  });

  it(`returns "${TIMES}N" with U+00D7 for N > 1`, () => {
    expect(observedOrderLabel(2)).toBe(`${TIMES}2`);
    expect(observedOrderLabel(3)).toBe(`${TIMES}3`);
    expect(observedOrderLabel(2)).not.toBe("x2");
  });
});

describe("observedOrderEdgePath", () => {
  describe("golden values", () => {
    it("TB self-loop arcs out to the right, bottom handle back to top handle", () => {
      expect(
        observedOrderEdgePath({
          sourceX: 100,
          sourceY: 144,
          targetX: 100,
          targetY: 100,
          sourcePosition: "bottom",
          isSelfLoop: true,
        }),
      ).toEqual({
        path: "M 100,144 C 220,180 220,64 100,100",
        labelX: 190,
        labelY: 122,
      });
    });

    it("TB same row draws a U under the row into the target's bottom", () => {
      // Left to right: depth 18. The label sits at t = 1/4, so
      // x = 100 + 200 * 5/32 and y = 140 + 18 * 9/16.
      expect(
        observedOrderEdgePath({
          sourceX: 100,
          sourceY: 140,
          targetX: 300,
          targetY: 100,
          sourcePosition: "bottom",
          isSelfLoop: false,
        }),
      ).toEqual({
        path: "M 100,140 C 100,158 300,158 300,140",
        labelX: 131.25,
        labelY: 150.125,
      });
    });

    it("TB forward draws a vertical S-curve", () => {
      expect(
        observedOrderEdgePath({
          sourceX: 100,
          sourceY: 140,
          targetX: 300,
          targetY: 190,
          sourcePosition: "bottom",
          isSelfLoop: false,
        }),
      ).toEqual({
        path: "M 100,140 C 100,165 300,165 300,190",
        labelX: 200,
        labelY: 165,
      });
    });

    it("LR self-loop arcs over the top of the node", () => {
      expect(
        observedOrderEdgePath({
          sourceX: 240,
          sourceY: 100,
          targetX: 100,
          targetY: 100,
          sourcePosition: "right",
          isSelfLoop: true,
        }),
      ).toEqual({
        path: "M 240,100 C 276,-20 64,-20 100,100",
        labelX: 170,
        labelY: 10,
      });
    });
  });

  describe("other branches", () => {
    it("TB forward clamps the curve to the minimum when the gap is small", () => {
      // gap 20 >= MIN_GAP, so forward; c = max(24, 10) = 24.
      expect(
        observedOrderEdgePath({
          sourceX: 100,
          sourceY: 140,
          targetX: 100,
          targetY: 160,
          sourcePosition: Position.Bottom,
          isSelfLoop: false,
        }),
      ).toEqual({
        path: "M 100,140 C 100,164 100,136 100,160",
        labelX: 100,
        labelY: 150,
      });
    });

    it("TB upward ends on the target's bottom edge, from below", () => {
      // yEnd = min(300, 100 + 44) = 144. The label sits at t = 3/4, so
      // x = (100 + 9 * 100 + 27 * 300 + 27 * 300) / 64
      // and y = (300 + 9 * 318 + 27 * 162 + 27 * 144) / 64.
      expect(
        observedOrderEdgePath({
          sourceX: 100,
          sourceY: 300,
          targetX: 300,
          targetY: 100,
          sourcePosition: Position.Bottom,
          isSelfLoop: false,
        }),
      ).toEqual({
        path: "M 100,300 C 100,318 300,162 300,144",
        labelX: 268.75,
        labelY: 178.5,
      });
    });

    it("LR forward draws a horizontal S-curve", () => {
      // c = max(24, 200 / 2) = 100.
      expect(
        observedOrderEdgePath({
          sourceX: 100,
          sourceY: 100,
          targetX: 300,
          targetY: 150,
          sourcePosition: Position.Right,
          isSelfLoop: false,
        }),
      ).toEqual({
        path: "M 100,100 C 200,100 200,150 300,150",
        labelX: 200,
        labelY: 125,
      });
    });

    it("LR backward ends on the target's right edge", () => {
      // xEnd = min(300, 100 + 140) = 240. The label sits at t = 3/4, so
      // x = (300 + 9 * 310 + 27 * 250 + 27 * 240) / 64.
      expect(
        observedOrderEdgePath({
          sourceX: 300,
          sourceY: 100,
          targetX: 100,
          targetY: 100,
          sourcePosition: Position.Right,
          isSelfLoop: false,
        }),
      ).toEqual({
        path: "M 300,100 C 310,100 250,100 240,100",
        labelX: 255,
        labelY: 100,
      });
    });
  });

  describe("A->B and B->A between siblings on one row draw different curves", () => {
    // Siblings share a rank, so both directions take the U; the edge running
    // back across the row is deeper, so each keeps its own curve. Each label
    // sits a quarter of the way along from its own source. In LR the arcs are
    // shallower than half a label, so the label is pushed out to x = 240 + 15
    // to clear the source node.
    it("TB: right-to-left is the deeper U", () => {
      const forward = observedOrderEdgePath({
        sourceX: 100,
        sourceY: 140,
        targetX: 300,
        targetY: 100,
        sourcePosition: Position.Bottom,
        isSelfLoop: false,
      });
      const back = observedOrderEdgePath({
        sourceX: 300,
        sourceY: 140,
        targetX: 100,
        targetY: 100,
        sourcePosition: Position.Bottom,
        isSelfLoop: false,
      });
      expect(forward).toEqual({
        path: "M 100,140 C 100,158 300,158 300,140",
        labelX: 131.25,
        labelY: 150.125,
      });
      expect(back).toEqual({
        path: "M 300,140 C 300,176 100,176 100,140",
        labelX: 268.75,
        labelY: 160.25,
      });
      expect(OBSERVED_TB_BACK_ARC_DEPTH).toBe(2 * OBSERVED_TB_ARC_DEPTH);
    });

    it("LR: bottom-to-top is the deeper U", () => {
      const forward = observedOrderEdgePath({
        sourceX: 240,
        sourceY: 100,
        targetX: 100,
        targetY: 200,
        sourcePosition: Position.Right,
        isSelfLoop: false,
      });
      const back = observedOrderEdgePath({
        sourceX: 240,
        sourceY: 200,
        targetX: 100,
        targetY: 100,
        sourcePosition: Position.Right,
        isSelfLoop: false,
      });
      expect(forward).toEqual({
        path: "M 240,100 C 250,100 250,200 240,200",
        labelX: 255,
        labelY: 115.625,
      });
      expect(back).toEqual({
        path: "M 240,200 C 260,200 260,100 240,100",
        labelX: 255,
        labelY: 184.375,
      });
      expect(OBSERVED_LR_BACK_ARC_DEPTH).toBe(2 * OBSERVED_LR_ARC_DEPTH);
    });
  });

  describe("self-loop is a visible arc, not a degenerate curve", () => {
    const coords = { sourceX: 100, sourceY: 144, targetX: 100, targetY: 100 };

    it("puts both control points away from both endpoints", () => {
      const { path } = observedOrderEdgePath({
        ...coords,
        sourcePosition: Position.Bottom,
        isSelfLoop: true,
      });
      const [p0, p1, p2, p3] = cubicPoints(path);
      expect(samePoint(p0, p3)).toBe(false);
      [p1, p2].forEach((control) => {
        expect(samePoint(control, p0)).toBe(false);
        expect(samePoint(control, p3)).toBe(false);
      });
      // The arc leaves the node's column (TB loops go out to the right).
      expect(p1[0]).toBeGreaterThan(p0[0]);
      expect(p2[0]).toBeGreaterThan(p3[0]);
    });

    it("differs from the non-loop path at the same coordinates, which collapses", () => {
      const loop = observedOrderEdgePath({
        ...coords,
        sourcePosition: Position.Bottom,
        isSelfLoop: true,
      });
      const fallback = observedOrderEdgePath({
        ...coords,
        sourcePosition: Position.Bottom,
        isSelfLoop: false,
      });
      // Without the loop flag the same handles give a zero-width U that
      // starts and ends on one point.
      expect(fallback.path).toBe("M 100,144 C 100,162 100,162 100,144");
      expect(loop.path).not.toBe(fallback.path);

      const [p0, , , p3] = cubicPoints(fallback.path);
      expect(samePoint(p0, p3)).toBe(true);
    });

    it("LR self-loop control points sit above the node", () => {
      const { path } = observedOrderEdgePath({
        sourceX: 240,
        sourceY: 100,
        targetX: 100,
        targetY: 100,
        sourcePosition: Position.Right,
        isSelfLoop: true,
      });
      const [p0, p1, p2, p3] = cubicPoints(path);
      expect(p1[1]).toBeLessThan(p0[1]);
      expect(p2[1]).toBeLessThan(p3[1]);
    });
  });

  describe("label placement from the layout pass", () => {
    const forward = {
      sourceX: 100,
      sourceY: 140,
      targetX: 300,
      targetY: 190,
      sourcePosition: Position.Bottom,
      isSelfLoop: false,
    };

    it("keeps the default spot when no placement is given", () => {
      const golden = {
        path: "M 100,140 C 100,165 300,165 300,190",
        labelX: 200,
        labelY: 165,
      };
      expect(observedOrderEdgePath(forward)).toEqual(golden);
      expect(
        observedOrderEdgePath({ ...forward, labelPlacement: null }),
      ).toEqual(golden);
    });

    it("puts the label at the point t on the same curve, plus the offset", () => {
      // t = 1/4: x = (27 * 100 + 27 * 100 + 9 * 300 + 300) / 64 = 131.25,
      // y = (27 * 140 + 27 * 165 + 9 * 165 + 190) / 64 = 154.84375.
      const placement: ObservedOrderLabelPlacement = { t: 0.25, dx: 17, dy: 0 };
      expect(
        observedOrderEdgePath({ ...forward, labelPlacement: placement }),
      ).toEqual({
        path: "M 100,140 C 100,165 300,165 300,190",
        labelX: 148.25,
        labelY: 154.84375,
      });
    });

    it("exposes the drawn control points, the default spot and its t", () => {
      expect(
        observedOrderEdgeCurve({
          sourceX: 100,
          sourceY: 140,
          targetX: 300,
          targetY: 100,
          sourcePosition: Position.Bottom,
          isSelfLoop: false,
        }),
      ).toEqual({
        points: [
          [100, 140],
          [100, 158],
          [300, 158],
          [300, 140],
        ],
        labelX: 131.25,
        labelY: 150.125,
        labelT: 0.25,
      });
    });

    it("evaluates a curve at both ends and at the self-loop apex", () => {
      const { points } = observedOrderEdgeCurve({
        sourceX: 100,
        sourceY: 144,
        targetX: 100,
        targetY: 100,
        sourcePosition: Position.Bottom,
        isSelfLoop: true,
      });
      expect(pointOnObservedOrderCurve(points, 0)).toEqual([100, 144]);
      expect(pointOnObservedOrderCurve(points, 1)).toEqual([100, 100]);
      expect(pointOnObservedOrderCurve(points, 0.5)).toEqual([190, 122]);
    });

    it("sizes the chip from its text", () => {
      expect(observedOrderLabelWidth(`${TIMES}2`)).toBe(26);
      expect(observedOrderLabelWidth(`${TIMES}12`)).toBe(34);
      expect(observedOrderLabelWidth(`${TIMES}1000`)).toBe(50);
    });
  });
});

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

type EdgeOverrides = {
  source?: string;
  target?: string;
  sourceX?: number;
  sourceY?: number;
  targetX?: number;
  targetY?: number;
  sourcePosition?: Position;
  targetPosition?: Position;
  transitionCount?: number;
  labelPlacement?: ObservedOrderLabelPlacement;
};

// Mirrors the edge AgentGraph.jsx buildFlowData emits for the observed layer
// (id "oe-<idx>", stroke + strokeWidth 1.5 style, data fields), with
// markerEnd as the ready string React Flow hands a custom edge.
const EDGE_STYLE: CSSProperties = { stroke: "currentColor", strokeWidth: 1.5 };

const renderEdge = ({
  source = "agent:a",
  target = "agent:a",
  sourceX = 100,
  sourceY = 144,
  targetX = 100,
  targetY = 100,
  sourcePosition = Position.Bottom,
  targetPosition = Position.Top,
  transitionCount = 3,
  labelPlacement,
}: EdgeOverrides = {}) =>
  render(
    <svg>
      <ObservedOrderEdge
        id="oe-0"
        source={source}
        target={target}
        sourceX={sourceX}
        sourceY={sourceY}
        targetX={targetX}
        targetY={targetY}
        sourcePosition={sourcePosition}
        targetPosition={targetPosition}
        data={{
          transition_count: transitionCount,
          is_self_loop: source === target,
          label_placement: labelPlacement,
        }}
        markerEnd="url(#m)"
        style={EDGE_STYLE}
      />
    </svg>,
  );

describe("ObservedOrderEdge", () => {
  beforeEach(() => {
    mocks.baseEdgeProps.mockClear();
  });

  it("wraps the edge in an observed-order-edge <g> carrying its endpoints", () => {
    renderEdge();

    const group = screen.getByTestId("observed-order-edge");
    expect(group.tagName.toLowerCase()).toBe("g");
    expect(group).toHaveAttribute("data-source", "agent:a");
    expect(group).toHaveAttribute("data-target", "agent:a");
    expect(group).toHaveAttribute("data-self-loop", "true");
    expect(group).toHaveAttribute("data-transition-count", "3");
    expect(
      within(group).getByTestId("observed-order-edge-path"),
    ).toBeInTheDocument();
  });

  it("draws a self-loop with the loop arc, not a degenerate bezier", () => {
    renderEdge();

    expect(screen.getByTestId("observed-order-edge-path")).toHaveAttribute(
      "d",
      "M 100,144 C 220,180 220,64 100,100",
    );
  });

  it("draws an LR self-loop over the top of the node", () => {
    renderEdge({
      sourceX: 240,
      sourceY: 100,
      targetX: 100,
      targetY: 100,
      sourcePosition: Position.Right,
      targetPosition: Position.Left,
    });

    expect(screen.getByTestId("observed-order-edge-path")).toHaveAttribute(
      "d",
      "M 240,100 C 276,-20 64,-20 100,100",
    );
  });

  it("passes id, markerEnd and style through to BaseEdge", () => {
    renderEdge();

    expect(mocks.baseEdgeProps).toHaveBeenCalledWith(
      expect.objectContaining({
        id: "oe-0",
        path: "M 100,144 C 220,180 220,64 100,100",
        markerEnd: "url(#m)",
        style: EDGE_STYLE,
      }),
    );
    expect(screen.getByTestId("observed-order-edge-path")).toHaveAttribute(
      "marker-end",
      "url(#m)",
    );
  });

  it("marks a same-row sibling transition as not a self-loop and draws the U", () => {
    renderEdge({
      source: "agent:a",
      target: "agent:b",
      sourceX: 100,
      sourceY: 140,
      targetX: 300,
      targetY: 100,
      transitionCount: 1,
    });

    const group = screen.getByTestId("observed-order-edge");
    expect(group).toHaveAttribute("data-source", "agent:a");
    expect(group).toHaveAttribute("data-target", "agent:b");
    expect(group).toHaveAttribute("data-self-loop", "false");
    expect(group).toHaveAttribute("data-transition-count", "1");
    expect(screen.getByTestId("observed-order-edge-path")).toHaveAttribute(
      "d",
      "M 100,140 C 100,158 300,158 300,140",
    );
  });

  it.each([2, 3])("shows the label for transition_count %i", (n) => {
    renderEdge({ transitionCount: n });

    const label = screen.getByTestId("observed-order-edge-label");
    expect(label).toHaveTextContent(`${TIMES}${n}`);
    expect(label).toHaveAttribute("data-source", "agent:a");
    expect(label).toHaveAttribute("data-target", "agent:a");
  });

  it("renders no label for a single transition", () => {
    renderEdge({ transitionCount: 1 });

    expect(screen.getByTestId("observed-order-edge")).toBeInTheDocument();
    expect(screen.queryByTestId("observed-order-edge-label")).toBeNull();
  });

  it("puts the label at the default spot without a label placement", () => {
    renderEdge();

    const label = screen.getByTestId("observed-order-edge-label");
    expect(label).toHaveAttribute("data-label-x", "190");
    expect(label).toHaveAttribute("data-label-y", "122");
  });

  it("puts the label where label_placement says, on the drawn curve", () => {
    renderEdge({ labelPlacement: { t: 0.5, dx: 0, dy: 10 } });

    const label = screen.getByTestId("observed-order-edge-label");
    expect(label).toHaveAttribute("data-label-x", "190");
    expect(label).toHaveAttribute("data-label-y", "132");
    // The curve itself does not move.
    expect(screen.getByTestId("observed-order-edge-path")).toHaveAttribute(
      "d",
      "M 100,144 C 220,180 220,64 100,100",
    );
  });
});
