import { Position } from "@xyflow/react";

// Pure geometry for the "As it ran" observed-order edges. Kept out of the
// component module so Fast Refresh can reload ObservedOrderEdge.tsx.
//
// Every edge is one cubic bezier, P0 -> P3. The label sits on the curve at
// t = 0.5. AgentNode has its target handle at Top and its source handle at
// Bottom in TB, and Left / Right in LR, so a self-loop leaves the source
// handle and loops back round into the target handle of the same node.

// How far a self-loop reaches out from the node.
export const OBSERVED_LOOP_REACH = 120;
// How far a self-loop's control points spread along the node edge.
export const OBSERVED_LOOP_SPREAD = 36;
// Depth of the U drawn when the target is on the same rank or behind. Siblings
// share a rank, so A->B and B->A between the same two nodes both take the U:
// the edge running back across the row (right to left in TB, bottom to top in
// LR) gets the deeper U, so the two directions never trace the same curve and
// each keeps its own label point.
export const OBSERVED_ARC_DEPTH = 40;
export const OBSERVED_BACK_ARC_DEPTH = 2 * OBSERVED_ARC_DEPTH;
// The dagre layout box for an AgentNode.
export const OBSERVED_NODE_WIDTH = 140;
export const OBSERVED_NODE_HEIGHT = 44;
// Below this forward gap an edge is treated as same-rank or backward.
export const OBSERVED_MIN_GAP = 8;
// The smallest control-point offset for a forward edge.
export const OBSERVED_FORWARD_MIN_CURVE = 24;

export type ObservedOrderPathInput = {
  sourceX: number;
  sourceY: number;
  targetX: number;
  targetY: number;
  sourcePosition: Position | string;
  isSelfLoop: boolean;
};

export type ObservedOrderPath = {
  path: string;
  labelX: number;
  labelY: number;
};

type Point = [number, number];

// "×N" (U+00D7) when a transition was seen more than once, else no label.
export function observedOrderLabel(count: number): string | null {
  return count > 1 ? `×${count}` : null;
}

function cubic(p0: Point, p1: Point, p2: Point, p3: Point): ObservedOrderPath {
  const [x0, y0] = p0;
  const [x1, y1] = p1;
  const [x2, y2] = p2;
  const [x3, y3] = p3;
  return {
    path: `M ${x0},${y0} C ${x1},${y1} ${x2},${y2} ${x3},${y3}`,
    labelX: (x0 + 3 * x1 + 3 * x2 + x3) / 8,
    labelY: (y0 + 3 * y1 + 3 * y2 + y3) / 8,
  };
}

function verticalPath(
  sx: number,
  sy: number,
  tx: number,
  ty: number,
  isSelfLoop: boolean,
): ObservedOrderPath {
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
  const depth = tx < sx ? OBSERVED_BACK_ARC_DEPTH : OBSERVED_ARC_DEPTH;
  return cubic(p0, [sx, sy + depth], [tx, yEnd + depth], [tx, yEnd]);
}

function horizontalPath(
  sx: number,
  sy: number,
  tx: number,
  ty: number,
  isSelfLoop: boolean,
): ObservedOrderPath {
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
  const depth = ty < sy ? OBSERVED_BACK_ARC_DEPTH : OBSERVED_ARC_DEPTH;
  return cubic(p0, [sx + depth, sy], [xEnd + depth, ty], [xEnd, ty]);
}

export function observedOrderEdgePath(
  input: ObservedOrderPathInput,
): ObservedOrderPath {
  const { sourceX, sourceY, targetX, targetY, sourcePosition, isSelfLoop } =
    input;
  const horizontal = sourcePosition === Position.Right;
  return horizontal
    ? horizontalPath(sourceX, sourceY, targetX, targetY, isSelfLoop)
    : verticalPath(sourceX, sourceY, targetX, targetY, isSelfLoop);
}
