import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CSSProperties, ReactNode } from "react";
import { Position } from "@xyflow/react";
import { render, screen, within } from "src/utils/test-utils";
import ObservedOrderEdge from "../ObservedOrderEdge";
import {
  OBSERVED_ARC_DEPTH,
  OBSERVED_BACK_ARC_DEPTH,
  OBSERVED_FORWARD_MIN_CURVE,
  OBSERVED_LOOP_REACH,
  OBSERVED_LOOP_SPREAD,
  OBSERVED_MIN_GAP,
  OBSERVED_NODE_HEIGHT,
  OBSERVED_NODE_WIDTH,
  observedOrderEdgePath,
  observedOrderLabel,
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

// ---------------------------------------------------------------------------
// Pure geometry
// ---------------------------------------------------------------------------

describe("observedOrderEdgePath constants", () => {
  it("pins the layout constants the arcs are sized against", () => {
    expect({
      OBSERVED_LOOP_REACH,
      OBSERVED_LOOP_SPREAD,
      OBSERVED_ARC_DEPTH,
      OBSERVED_NODE_WIDTH,
      OBSERVED_NODE_HEIGHT,
      OBSERVED_MIN_GAP,
      OBSERVED_FORWARD_MIN_CURVE,
    }).toEqual({
      OBSERVED_LOOP_REACH: 120,
      OBSERVED_LOOP_SPREAD: 36,
      OBSERVED_ARC_DEPTH: 40,
      OBSERVED_NODE_WIDTH: 140,
      OBSERVED_NODE_HEIGHT: 44,
      OBSERVED_MIN_GAP: 8,
      OBSERVED_FORWARD_MIN_CURVE: 24,
    });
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
        path: "M 100,140 C 100,180 300,180 300,140",
        labelX: 200,
        labelY: 170,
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
      // yEnd = min(300, 100 + 44) = 144.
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
        path: "M 100,300 C 100,340 300,184 300,144",
        labelX: 200,
        labelY: 252,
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
      // xEnd = min(300, 100 + 140) = 240.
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
        path: "M 300,100 C 340,100 280,100 240,100",
        labelX: 300,
        labelY: 100,
      });
    });
  });

  describe("A->B and B->A between siblings on one row draw different curves", () => {
    // Siblings share a rank, so both directions take the U; the edge running
    // back across the row is deeper, so each keeps its own curve and label.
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
        path: "M 100,140 C 100,180 300,180 300,140",
        labelX: 200,
        labelY: 170,
      });
      expect(back).toEqual({
        path: "M 300,140 C 300,220 100,220 100,140",
        labelX: 200,
        labelY: 200,
      });
      expect(OBSERVED_BACK_ARC_DEPTH).toBe(2 * OBSERVED_ARC_DEPTH);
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
        path: "M 240,100 C 280,100 280,200 240,200",
        labelX: 270,
        labelY: 150,
      });
      expect(back).toEqual({
        path: "M 240,200 C 320,200 320,100 240,100",
        labelX: 300,
        labelY: 150,
      });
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
      expect(fallback.path).toBe("M 100,144 C 100,184 100,184 100,144");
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
      "M 100,140 C 100,180 300,180 300,140",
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
});
