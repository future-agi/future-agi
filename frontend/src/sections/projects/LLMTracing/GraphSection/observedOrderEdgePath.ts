import { Position } from "@xyflow/react";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  LAYOUT_RANKSEP_LR,
  LAYOUT_RANKSEP_TB,
  STOP_GAP_LR,
  STOP_GAP_TB,
} from "./agentGraphLayout";

// Pure geometry for the "As it ran" observed-order edges. Kept out of the
// component module so Fast Refresh can reload ObservedOrderEdge.tsx.
//
// Every edge is one cubic bezier, P0 -> P3. AgentNode has its target handle at
// Top and its source handle at Bottom in TB, and Left / Right in LR, so a
// self-loop leaves the source handle and loops back round into the target
// handle of the same node. The label sits on the curve at t = 1/2, except on
// a U (see below): at t = 1/4 when the target is on the same rank, and at
// t = 3/4 when the target is on an earlier rank.
//
// That default spot only knows about the edge's own two nodes. The layout
// pass in observedOrderLabelLayout.ts looks at the whole graph and, when the
// default would cover a node, a topology label or another chip, hands the
// edge a label placement instead: a point on the edge's own curve plus an
// offset. Once React Flow has measured the nodes, the pass works from the
// drawn boxes and handles, so the curve it checks is the curve drawn. Before
// that it works from the layout boxes; the point is still taken on the curve
// as drawn, so the chip stays with its edge.

// How far a self-loop reaches out from the node.
export const OBSERVED_LOOP_REACH = 120;
// How far a self-loop's control points spread along the node edge.
export const OBSERVED_LOOP_SPREAD = 36;
// The dagre layout box for an AgentNode.
export const OBSERVED_NODE_WIDTH = AGENT_NODE_WIDTH;
export const OBSERVED_NODE_HEIGHT = AGENT_NODE_HEIGHT;
// Below this forward gap an edge is treated as same-rank or backward.
export const OBSERVED_MIN_GAP = 8;
// The smallest control-point offset for a forward edge.
export const OBSERVED_FORWARD_MIN_CURVE = 24;

// The "×N" chip ObservedOrderEdge draws: one 18px s1 line plus a 1px border
// above and below. OBSERVED_LABEL_WIDTH is the nominal width the LR arcs are
// sized against; the chip itself is drawn at observedOrderLabelWidth(label),
// which the layout pass also uses.
export const OBSERVED_LABEL_HEIGHT = 20;
export const OBSERVED_LABEL_WIDTH = 30;
// Width given to each character of the label. 12px Inter digits and "×" are
// about 7.4px wide at weight 500, so 8px leaves room to spare.
export const OBSERVED_LABEL_CHAR_WIDTH = 8;
// 4px padding and a 1px border on each side of the text.
export const OBSERVED_LABEL_INSET = 10;
// Space kept clear between a label and whatever lies past the arc.
export const OBSERVED_ARC_CLEARANCE = 4;

// The room past a rank's box edge for a U: up to the Stop pill or the next
// rank, whichever is nearer.
export const OBSERVED_TB_ARC_ROOM = Math.min(STOP_GAP_TB, LAYOUT_RANKSEP_TB);
export const OBSERVED_LR_ARC_ROOM = Math.min(STOP_GAP_LR, LAYOUT_RANKSEP_LR);

// A level U whose control points sit `depth` past its ends reaches 3/4 of
// `depth`. This is the largest multiple of 4 whose deepest point stays
// strictly short of `limit`.
const arcDepthBelow = (limit: number) => 4 * (Math.ceil(limit / 3) - 1);

// Depth of the U drawn when the target is on the same rank or behind.
// Siblings share a rank, so A->B and B->A between the same two nodes both
// take the U. The edge running back across the row (right to left in TB,
// bottom to top in LR) reaches as deep as the room allows while still leaving
// half a label and the clearance free; the other direction goes half as deep,
// so the two directions never trace the same curve. A label's extent along
// the bend is its height in TB and its width in LR.
export const OBSERVED_TB_BACK_ARC_DEPTH = arcDepthBelow(
  OBSERVED_TB_ARC_ROOM - OBSERVED_LABEL_HEIGHT / 2 - OBSERVED_ARC_CLEARANCE,
);
export const OBSERVED_TB_ARC_DEPTH = OBSERVED_TB_BACK_ARC_DEPTH / 2;
export const OBSERVED_LR_BACK_ARC_DEPTH = arcDepthBelow(
  OBSERVED_LR_ARC_ROOM - OBSERVED_LABEL_WIDTH / 2 - OBSERVED_ARC_CLEARANCE,
);
export const OBSERVED_LR_ARC_DEPTH = OBSERVED_LR_BACK_ARC_DEPTH / 2;

// Where the layout pass puts a chip: the point at `t` on the edge's own curve,
// moved by (dx, dy). The pass keeps each offset small (see
// observedOrderLabelLayout.ts), so the chip touches its curve, sits just
// beside it, or sits against a topology label that lies on the curve.
export type ObservedOrderLabelPlacement = {
  t: number;
  dx: number;
  dy: number;
};

export type ObservedOrderPathInput = {
  sourceX: number;
  sourceY: number;
  targetX: number;
  targetY: number;
  sourcePosition: Position | string;
  isSelfLoop: boolean;
  // Omitted or null: the default spot described at the top of this file.
  labelPlacement?: ObservedOrderLabelPlacement | null;
};

export type ObservedOrderPath = {
  path: string;
  labelX: number;
  labelY: number;
};

type Point = [number, number];

export type ObservedOrderCurvePoints = readonly [Point, Point, Point, Point];

// One edge's cubic and its default label spot. labelT is the curve parameter
// the default spot was taken at; the spot can sit a little off the curve
// where it is clamped clear of the source node.
export type ObservedOrderCurve = {
  points: ObservedOrderCurvePoints;
  labelX: number;
  labelY: number;
  labelT: number;
};

// Bernstein weights of a cubic at one t, over a common denominator, so integer
// points give exact label coordinates.
type CurveWeights = readonly [number, number, number, number, number];
type LabelSpot = { t: number; weights: CurveWeights };
// t = 1/2: the middle of the curve.
const AT_HALF: LabelSpot = { t: 1 / 2, weights: [1, 3, 3, 1, 8] };
// t = 1/4: a quarter of the way along from the source, for a U whose target
// is on the same rank. The two directions of such a U are too shallow to keep
// their labels apart by depth alone, so each label sits near its own source
// and the pair separates along the row. The label is then pushed out past the
// source handle by half its extent, so it never covers the source node.
const AT_QUARTER: LabelSpot = { t: 1 / 4, weights: [27, 27, 9, 1, 64] };
// t = 3/4: a quarter of the way back from the target, for a U whose target is
// on an earlier rank. When that rank is the one just before the source's, the
// label lands in the gap between the two ranks, clear of both nodes whatever
// the offset across the row. Nearer the source it would sit on the source
// node.
const AT_THREE_QUARTERS: LabelSpot = {
  t: 3 / 4,
  weights: [1, 9, 27, 27, 64],
};

// "×N" (U+00D7) when a transition was seen more than once, else no label.
export function observedOrderLabel(count: number): string | null {
  return count > 1 ? `×${count}` : null;
}

// The width ObservedOrderEdge draws a label's chip at.
export function observedOrderLabelWidth(label: string): number {
  return (
    OBSERVED_LABEL_INSET + OBSERVED_LABEL_CHAR_WIDTH * Array.from(label).length
  );
}

function cubic(
  p0: Point,
  p1: Point,
  p2: Point,
  p3: Point,
  spot: LabelSpot = AT_HALF,
): ObservedOrderCurve {
  const [x0, y0] = p0;
  const [x1, y1] = p1;
  const [x2, y2] = p2;
  const [x3, y3] = p3;
  const [w0, w1, w2, w3, total] = spot.weights;
  return {
    points: [p0, p1, p2, p3],
    labelX: (w0 * x0 + w1 * x1 + w2 * x2 + w3 * x3) / total,
    labelY: (w0 * y0 + w1 * y1 + w2 * y2 + w3 * y3) / total,
    labelT: spot.t,
  };
}

function verticalPath(
  sx: number,
  sy: number,
  tx: number,
  ty: number,
  isSelfLoop: boolean,
): ObservedOrderCurve {
  const p0: Point = [sx, sy];
  if (isSelfLoop) {
    // Out to the right of the node: bottom handle back into the top handle.
    return cubic(
      p0,
      [sx + OBSERVED_LOOP_REACH, sy + OBSERVED_LOOP_SPREAD],
      [tx + OBSERVED_LOOP_REACH, ty - OBSERVED_LOOP_SPREAD],
      [tx, ty],
    );
  }
  if (ty - sy >= OBSERVED_MIN_GAP) {
    const c = Math.max(OBSERVED_FORWARD_MIN_CURVE, (ty - sy) / 2);
    return cubic(p0, [sx, sy + c], [tx, ty - c], [tx, ty]);
  }
  // Same rank or upward: a U under the row that enters the target from below.
  const yEnd = Math.min(sy, ty + OBSERVED_NODE_HEIGHT);
  const depth = tx < sx ? OBSERVED_TB_BACK_ARC_DEPTH : OBSERVED_TB_ARC_DEPTH;
  const upward = yEnd < sy;
  const u = cubic(
    p0,
    [sx, sy + depth],
    [tx, yEnd + depth],
    [tx, yEnd],
    upward ? AT_THREE_QUARTERS : AT_QUARTER,
  );
  if (upward) return u;
  // Keep the whole label below the source node.
  const clear = sy + OBSERVED_LABEL_HEIGHT / 2;
  return { ...u, labelY: Math.max(u.labelY, clear) };
}

function horizontalPath(
  sx: number,
  sy: number,
  tx: number,
  ty: number,
  isSelfLoop: boolean,
): ObservedOrderCurve {
  const p0: Point = [sx, sy];
  if (isSelfLoop) {
    // Over the top of the node: right handle back into the left handle.
    return cubic(
      p0,
      [sx + OBSERVED_LOOP_SPREAD, sy - OBSERVED_LOOP_REACH],
      [tx - OBSERVED_LOOP_SPREAD, ty - OBSERVED_LOOP_REACH],
      [tx, ty],
    );
  }
  if (tx - sx >= OBSERVED_MIN_GAP) {
    const c = Math.max(OBSERVED_FORWARD_MIN_CURVE, (tx - sx) / 2);
    return cubic(p0, [sx + c, sy], [tx - c, ty], [tx, ty]);
  }
  // Same rank or backward: a U out to the right, into the target's right side.
  const xEnd = Math.min(sx, tx + OBSERVED_NODE_WIDTH);
  const depth = ty < sy ? OBSERVED_LR_BACK_ARC_DEPTH : OBSERVED_LR_ARC_DEPTH;
  const backward = xEnd < sx;
  const u = cubic(
    p0,
    [sx + depth, sy],
    [xEnd + depth, ty],
    [xEnd, ty],
    backward ? AT_THREE_QUARTERS : AT_QUARTER,
  );
  if (backward) return u;
  // Keep the whole label right of the source node. The LR arcs are shallower
  // than half a label, so this moves the label off the curve's quarter point.
  const clear = sx + OBSERVED_LABEL_WIDTH / 2;
  return { ...u, labelX: Math.max(u.labelX, clear) };
}

// The cubic an edge is drawn with and its default label spot.
export function observedOrderEdgeCurve(
  input: ObservedOrderPathInput,
): ObservedOrderCurve {
  const { sourceX, sourceY, targetX, targetY, sourcePosition, isSelfLoop } =
    input;
  const horizontal = sourcePosition === Position.Right;
  return horizontal
    ? horizontalPath(sourceX, sourceY, targetX, targetY, isSelfLoop)
    : verticalPath(sourceX, sourceY, targetX, targetY, isSelfLoop);
}

// The point at t on a cubic.
export function pointOnObservedOrderCurve(
  points: ObservedOrderCurvePoints,
  t: number,
): Point {
  const [[x0, y0], [x1, y1], [x2, y2], [x3, y3]] = points;
  const s = 1 - t;
  const a = s * s * s;
  const b = 3 * s * s * t;
  const c = 3 * s * t * t;
  const d = t * t * t;
  return [a * x0 + b * x1 + c * x2 + d * x3, a * y0 + b * y1 + c * y2 + d * y3];
}

export function observedOrderEdgePath(
  input: ObservedOrderPathInput,
): ObservedOrderPath {
  const { points, labelX, labelY } = observedOrderEdgeCurve(input);
  const [[x0, y0], [x1, y1], [x2, y2], [x3, y3]] = points;
  const path = `M ${x0},${y0} C ${x1},${y1} ${x2},${y2} ${x3},${y3}`;
  const placement = input.labelPlacement;
  if (!placement) return { path, labelX, labelY };
  const [x, y] = pointOnObservedOrderCurve(points, placement.t);
  return { path, labelX: x + placement.dx, labelY: y + placement.dy };
}
