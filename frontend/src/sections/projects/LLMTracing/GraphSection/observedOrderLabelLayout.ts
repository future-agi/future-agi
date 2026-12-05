import { Position, getBezierPath } from "@xyflow/react";
import { AGENT_NODE_HEIGHT, AGENT_NODE_WIDTH } from "./agentGraphLayout";
import {
  OBSERVED_LABEL_CHAR_WIDTH,
  OBSERVED_LABEL_HEIGHT,
  observedOrderEdgeCurve,
  observedOrderLabel,
  observedOrderLabelWidth,
  pointOnObservedOrderCurve,
  type ObservedOrderCurve,
  type ObservedOrderLabelPlacement,
  type ObservedOrderPathInput,
} from "./observedOrderEdgePath";

// Places the "×N" chips of the "As it ran" layer against the whole laid-out
// graph. observedOrderEdgePath picks a default spot from the edge's own two
// nodes; this pass checks every default against every node box (Start and
// Stop included), every topology edge label and every chip already placed.
// When the default is taken it moves the chip along its own curve, or just
// beside it, or as a last resort against a topology label that sits on the
// curve, and records where in the edge's data as `label_placement`.
//
// Pure and deterministic: the same flow always gives the same placements.
// Sizes are the layout model, not measured ones: every node is the
// AGENT_NODE_WIDTH x AGENT_NODE_HEIGHT box it was laid out in (a sentinel's
// pill sits inside that box), handles sit on that box's edges, and chips are
// the size ObservedOrderEdge draws them at.

export type LabelRect = {
  left: number;
  right: number;
  top: number;
  bottom: number;
};

type XY = { x: number; y: number };

export type PlacementNode = { id: string; position: XY };

export type PlacementEdge = {
  id: string;
  source: string;
  target: string;
  type?: string;
  label?: unknown;
  labelBgPadding?: readonly number[];
  data?: {
    transition_count?: number;
    label_placement?: ObservedOrderLabelPlacement;
  };
};

export type PlacementFlow<
  N extends PlacementNode = PlacementNode,
  E extends PlacementEdge = PlacementEdge,
> = { nodes: N[]; edges: E[] };

// Rects that only touch, or overlap by float rounding, do not collide.
export const LABEL_OVERLAP_TOLERANCE = 0.01;

// How far the standoff ring stands a chip off its own curve. Most placements
// keep a point of the curve inside the chip or on its border; the standoff
// ring stands the chip this far off, for spots where a fixed label sits
// right on the curve. Only the last resort goes further: a chip set against
// a topology label its curve runs through, when that label is too wide to
// clear within this gap.
export const OBSERVED_LABEL_MAX_PATH_GAP = 12;

// A topology label is 12px text (see buildFlowData) on a rect padded by its
// labelBgPadding. The text line is taken as 16px and each character as wide
// as on an observed chip.
export const TOPOLOGY_LABEL_LINE_HEIGHT = 16;
// The larger of the paddings buildFlowData sets, for a label without one.
const FALLBACK_TOPOLOGY_LABEL_PADDING = [5, 3];

// Curve parameters tried: t = i / 32 strictly inside the curve.
const CURVE_STEPS = 32;

// An offset from a point on the curve: [ox, oy, gx, gy]. The chip's centre
// moves ox half widths across and oy half heights down, then a further
// OBSERVED_LABEL_MAX_PATH_GAP across when gx is 1 and down when gy is 1 (in
// the direction of ox / oy). At most one of gx, gy is 1, so the point is
// never further than that gap from the chip.
type Offset = readonly [number, number, number, number];

// The chip centred on the point, then pushed so the point sits on the middle
// of an edge, then on a corner. The point stays inside the chip or on its
// border.
const TOUCHING_OFFSETS: ReadonlyArray<Offset> = [
  [0, 0, 0, 0],
  [0, 1, 0, 0],
  [0, -1, 0, 0],
  [1, 0, 0, 0],
  [-1, 0, 0, 0],
  [1, 1, 0, 0],
  [-1, 1, 0, 0],
  [1, -1, 0, 0],
  [-1, -1, 0, 0],
];

// The standoff ring: the chip stood the gap clear of the point, beside it,
// below or above it, or past a corner along one axis.
const STANDOFF_OFFSETS: ReadonlyArray<Offset> = [
  [1, 0, 1, 0],
  [-1, 0, 1, 0],
  [0, 1, 0, 1],
  [0, -1, 0, 1],
  [1, 1, 1, 0],
  [-1, 1, 1, 0],
  [1, -1, 1, 0],
  [-1, -1, 1, 0],
  [1, 1, 0, 1],
  [-1, 1, 0, 1],
  [1, -1, 0, 1],
  [-1, -1, 0, 1],
];

// How many blocked spots the repair step tries for one chip before giving up.
const REPAIR_ATTEMPTS = 64;

export const rectAround = (
  x: number,
  y: number,
  width: number,
  height: number,
): LabelRect => ({
  left: x - width / 2,
  right: x + width / 2,
  top: y - height / 2,
  bottom: y + height / 2,
});

export const rectsOverlap = (a: LabelRect, b: LabelRect): boolean =>
  a.left < b.right - LABEL_OVERLAP_TOLERANCE &&
  b.left < a.right - LABEL_OVERLAP_TOLERANCE &&
  a.top < b.bottom - LABEL_OVERLAP_TOLERANCE &&
  b.top < a.bottom - LABEL_OVERLAP_TOLERANCE;

// Whether (x, y) lies inside the rect or on its border.
const rectContains = (rect: LabelRect, x: number, y: number): boolean =>
  rect.left <= x && x <= rect.right && rect.top <= y && y <= rect.bottom;

const overlapArea = (a: LabelRect, b: LabelRect): number =>
  Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left)) *
  Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));

// The layout box a node was placed in.
export const nodeLayoutRect = ({ x, y }: XY): LabelRect => ({
  left: x,
  right: x + AGENT_NODE_WIDTH,
  top: y,
  bottom: y + AGENT_NODE_HEIGHT,
});

const isVertical = (direction: string) => direction === "TB";

// The handles React Flow hands an edge between two laid-out nodes, taken on
// the edges of their layout boxes: Bottom to Top in TB, Right to Left in LR,
// as AgentNode places them.
export function observedOrderHandles(
  direction: string,
  source: XY,
  target: XY,
  isSelfLoop: boolean,
): ObservedOrderPathInput {
  return isVertical(direction)
    ? {
        sourceX: source.x + AGENT_NODE_WIDTH / 2,
        sourceY: source.y + AGENT_NODE_HEIGHT,
        targetX: target.x + AGENT_NODE_WIDTH / 2,
        targetY: target.y,
        sourcePosition: Position.Bottom,
        isSelfLoop,
      }
    : {
        sourceX: source.x + AGENT_NODE_WIDTH,
        sourceY: source.y + AGENT_NODE_HEIGHT / 2,
        targetX: target.x,
        targetY: target.y + AGENT_NODE_HEIGHT / 2,
        sourcePosition: Position.Right,
        isSelfLoop,
      };
}

// The size of a topology edge's label, or null when it has none.
export function topologyLabelSize(
  edge: PlacementEdge,
): { width: number; height: number } | null {
  if (typeof edge.label !== "string" || !edge.label) return null;
  const [padX, padY] = edge.labelBgPadding ?? FALLBACK_TOPOLOGY_LABEL_PADDING;
  return {
    width: 2 * padX + OBSERVED_LABEL_CHAR_WIDTH * Array.from(edge.label).length,
    height: 2 * padY + TOPOLOGY_LABEL_LINE_HEIGHT,
  };
}

// Where React Flow's default bezier edge puts each topology label.
export function topologyLabelRects(
  flow: PlacementFlow,
  direction: string,
): LabelRect[] {
  const positions = new Map(flow.nodes.map((node) => [node.id, node.position]));
  const rects: LabelRect[] = [];
  flow.edges.forEach((edge) => {
    if (edge.type === "observedOrder") return;
    const size = topologyLabelSize(edge);
    const source = positions.get(edge.source);
    const target = positions.get(edge.target);
    if (!size || !source || !target) return;
    const handles = observedOrderHandles(direction, source, target, false);
    const [, labelX, labelY] = getBezierPath({
      sourceX: handles.sourceX,
      sourceY: handles.sourceY,
      sourcePosition: handles.sourcePosition as Position,
      targetX: handles.targetX,
      targetY: handles.targetY,
      targetPosition: isVertical(direction) ? Position.Top : Position.Left,
    });
    rects.push(rectAround(labelX, labelY, size.width, size.height));
  });
  return rects;
}

type Candidate = {
  // null: the default spot.
  placement: ObservedOrderLabelPlacement | null;
  rect: LabelRect;
  // Whether the rect covers a node box or a topology label.
  blocked: boolean;
};

type Entry = { id: string; candidates: Candidate[] };

// Every spot tried for one chip, best first: the default spot, then each
// touching offset at every t (nearest the default t first), then the
// standoff ring the same way, then the spots against each topology label the
// curve runs through.
function chipCandidates(
  curve: ObservedOrderCurve,
  width: number,
  fixed: LabelRect[],
  topologyLabels: LabelRect[],
): Candidate[] {
  const height = OBSERVED_LABEL_HEIGHT;
  const steps: number[] = [];
  for (let i = 1; i < CURVE_STEPS; i += 1) steps.push(i / CURVE_STEPS);
  const fromDefault = (t: number) => Math.abs(t - curve.labelT);
  steps.sort((a, b) => fromDefault(a) - fromDefault(b) || a - b);
  const points = steps.map((t) => ({
    t,
    point: pointOnObservedOrderCurve(curve.points, t),
  }));
  const make = (
    placement: ObservedOrderLabelPlacement | null,
    x: number,
    y: number,
  ): Candidate => {
    const rect = rectAround(x, y, width, height);
    return {
      placement,
      rect,
      blocked: fixed.some((other) => rectsOverlap(rect, other)),
    };
  };
  const candidates = [make(null, curve.labelX, curve.labelY)];
  const gap = OBSERVED_LABEL_MAX_PATH_GAP;
  [TOUCHING_OFFSETS, STANDOFF_OFFSETS].forEach((offsets) => {
    points.forEach(({ t, point: [x, y] }) => {
      offsets.forEach(([ox, oy, gx, gy]) => {
        const dx = ox * (width / 2 + gx * gap);
        const dy = oy * (height / 2 + gy * gap);
        candidates.push(make({ t, dx, dy }, x + dx, y + dy));
      });
    });
  });
  // The last resort, for a topology label on the curve that reaches further
  // than the gap either side of it (a two-digit count, or a count with its
  // cost, on a straight edge): the chip set against each side of that label
  // in turn, level with the point on the curve.
  points.forEach(({ t, point: [x, y] }) => {
    topologyLabels.forEach((label) => {
      if (!rectContains(label, x, y)) return;
      const sides: ReadonlyArray<readonly [number, number]> = [
        [label.right + width / 2 - x, 0],
        [label.left - width / 2 - x, 0],
        [0, label.bottom + height / 2 - y],
        [0, label.top - height / 2 - y],
      ];
      sides.forEach(([dx, dy]) => {
        candidates.push(make({ t, dx, dy }, x + dx, y + dy));
      });
    });
  });
  return candidates;
}

// Chooses a spot for every labelled observed edge and returns the ones that
// leave the default spot, keyed by edge id.
//
// 1. Every chip whose default spot is clear of nodes, topology labels and
//    the chips kept before it stays there.
// 2. Each remaining chip, in edge order, takes the first clear candidate.
// 3. If none is clear, a candidate blocked by exactly one placed chip is
//    tried, moving that chip to its own first spot that is then clear.
// 4. Failing that, the candidate with the least overlap is used, so the pass
//    never throws on a crowded graph.
export function placeObservedOrderLabels(
  flow: PlacementFlow,
  direction: string,
): Record<string, ObservedOrderLabelPlacement> {
  const positions = new Map(flow.nodes.map((node) => [node.id, node.position]));
  const topologyLabels = topologyLabelRects(flow, direction);
  const fixed = [
    ...flow.nodes.map((node) => nodeLayoutRect(node.position)),
    ...topologyLabels,
  ];

  const entries: Entry[] = [];
  flow.edges.forEach((edge) => {
    if (edge.type !== "observedOrder") return;
    const label = observedOrderLabel(edge.data?.transition_count ?? 1);
    const source = positions.get(edge.source);
    const target = positions.get(edge.target);
    if (!label || !source || !target) return;
    const curve = observedOrderEdgeCurve(
      observedOrderHandles(
        direction,
        source,
        target,
        edge.source === edge.target,
      ),
    );
    entries.push({
      id: edge.id,
      candidates: chipCandidates(
        curve,
        observedOrderLabelWidth(label),
        fixed,
        topologyLabels,
      ),
    });
  });
  if (!entries.length) return {};

  const entryById = new Map(entries.map((entry) => [entry.id, entry]));
  const chosen = new Map<string, Candidate>();
  // Clear of fixed rects, of every chosen chip but `skip`, and of `extra`.
  const isClear = (
    candidate: Candidate,
    skip?: string,
    extra?: LabelRect,
  ): boolean => {
    if (candidate.blocked) return false;
    if (extra && rectsOverlap(candidate.rect, extra)) return false;
    for (const [id, other] of chosen) {
      if (id !== skip && rectsOverlap(candidate.rect, other.rect)) {
        return false;
      }
    }
    return true;
  };

  const pending: Entry[] = [];
  entries.forEach((entry) => {
    const [initial] = entry.candidates;
    if (isClear(initial)) chosen.set(entry.id, initial);
    else pending.push(entry);
  });

  const repair = (entry: Entry): boolean => {
    let attempts = 0;
    for (const candidate of entry.candidates) {
      if (attempts >= REPAIR_ATTEMPTS) return false;
      if (candidate.blocked) continue;
      const blockers = [...chosen].filter(([, other]) =>
        rectsOverlap(candidate.rect, other.rect),
      );
      if (blockers.length !== 1) continue;
      attempts += 1;
      const [blockerId] = blockers[0];
      const blocker = entryById.get(blockerId);
      const moved = blocker?.candidates.find((other) =>
        isClear(other, blockerId, candidate.rect),
      );
      if (moved) {
        chosen.set(blockerId, moved);
        chosen.set(entry.id, candidate);
        return true;
      }
    }
    return false;
  };

  const leastOverlap = (entry: Entry): Candidate => {
    let best = entry.candidates[0];
    let bestCost = Infinity;
    entry.candidates.forEach((candidate) => {
      let cost = 0;
      fixed.forEach((other) => {
        cost += overlapArea(candidate.rect, other);
      });
      chosen.forEach((other) => {
        cost += overlapArea(candidate.rect, other.rect);
      });
      if (cost < bestCost) {
        best = candidate;
        bestCost = cost;
      }
    });
    return best;
  };

  pending.forEach((entry) => {
    const free = entry.candidates.find((candidate) => isClear(candidate));
    if (free) {
      chosen.set(entry.id, free);
      return;
    }
    if (repair(entry)) return;
    chosen.set(entry.id, leastOverlap(entry));
  });

  const placements: Record<string, ObservedOrderLabelPlacement> = {};
  entries.forEach((entry) => {
    const placement = chosen.get(entry.id)?.placement;
    if (placement) placements[entry.id] = placement;
  });
  return placements;
}

// The flow with each moved chip's placement merged into its edge's data.
// Returns the same flow object when no chip moves.
export function withObservedOrderLabelPlacements<
  N extends PlacementNode,
  E extends PlacementEdge,
>(flow: PlacementFlow<N, E>, direction: string): PlacementFlow<N, E> {
  const placements = placeObservedOrderLabels(flow, direction);
  if (!Object.keys(placements).length) return flow;
  return {
    ...flow,
    edges: flow.edges.map((edge) => {
      const placement = placements[edge.id];
      if (!placement) return edge;
      return { ...edge, data: { ...edge.data, label_placement: placement } };
    }),
  };
}
