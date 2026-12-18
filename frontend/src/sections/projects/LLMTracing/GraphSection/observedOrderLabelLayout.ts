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
// Pure and deterministic: the same flow and geometry always give the same
// placements.
//
// Node geometry: once React Flow has measured every node, AgentGraph passes
// each node's drawn box and handle points (measuredPlacementGeometry), so the
// boxes and curves checked here are the ones on screen. Until then, and for
// any node the geometry leaves out, a node is the AGENT_NODE_WIDTH x
// AGENT_NODE_HEIGHT box it was laid out in, with its handles on that box's
// edges. Chips are the size ObservedOrderEdge draws them at. Topology label
// sizes are always estimated from their text, so clearance from them is best
// effort.
//
// Cost: every chip's default spot is checked first, against a uniform grid of
// the obstacles, so when every default is clear each chip costs one
// candidate and a few grid cells. Other spots are built only for a chip
// whose default is taken, best first (see chipCandidates), never more than
// OBSERVED_LABEL_CANDIDATE_LIMIT of them, and for at most
// OBSERVED_LABEL_REPAIR_ATTEMPTS placed chips that its repair tries to move.
// Each chip's spots are built once, so in all:
//   candidates <= chips + blocked * (1 + OBSERVED_LABEL_REPAIR_ATTEMPTS)
//                                  * (OBSERVED_LABEL_CANDIDATE_LIMIT - 1)
// where `blocked` counts the chips whose default is taken.
//
// A lookup that only needs to know whether a spot is taken stops at the first
// rect it overlaps, and the repair step's "one blocker" test stops at the
// second, so a crowded cell is not read in full for a yes-or-no answer. The
// least-overlap fallback stops adding up a spot's overlap once it cannot beat
// the best spot so far, and reads at most OBSERVED_LABEL_FALLBACK_CHECKS rects
// for each chip it places.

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

// Where one node is drawn: its box, and the points its edges leave from
// (source) and arrive at (target). A missing point is the middle of the box
// side AgentNode puts that handle on.
export type PlacementNodeGeometry = {
  rect: LabelRect;
  source?: XY;
  target?: XY;
};

// Drawn geometry by node id. Nodes it leaves out keep their layout box.
export type PlacementGeometry = ReadonlyMap<string, PlacementNodeGeometry>;

// What one placement pass did, for tests and for checking its cost. Every
// count is added to, so one object can total several passes.
export type ObservedOrderLabelWork = {
  // Labelled observed edges placed.
  chips: number;
  // Chips kept at their default spot by step 1 (see placeObservedOrderLabels);
  // the rest are the blocked chips.
  defaultClear: number;
  // Spots built for chips, each checked once against the fixed rects.
  candidates: number;
  // Lookups in the obstacle grids.
  queries: number;
  // Grid cells those lookups read.
  cellVisits: number;
  // Rects those lookups read; a yes-or-no lookup stops at the first overlap.
  obstacleChecks: number;
  // Chips placed by the least-overlap fallback (step 4).
  fallbacks: number;
  // The part of obstacleChecks read by that fallback.
  fallbackChecks: number;
};

export const createObservedOrderLabelWork = (): ObservedOrderLabelWork => ({
  chips: 0,
  defaultClear: 0,
  candidates: 0,
  queries: 0,
  cellVisits: 0,
  obstacleChecks: 0,
  fallbacks: 0,
  fallbackChecks: 0,
});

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

// Side of one cell of the obstacle grids. A chip no wider than this (any
// count below 100000) covers at most 2 x 2 cells.
export const OBSERVED_LABEL_GRID_CELL = 64;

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

// The most spots built for one chip: the default, every touching and
// standoff spot (652 in all), and room for the last resort against up to
// three topology labels at each point of the curve.
export const OBSERVED_LABEL_CANDIDATE_LIMIT = 1024;

// How many blocked spots the repair step tries for one chip before giving up.
export const OBSERVED_LABEL_REPAIR_ATTEMPTS = 64;

// The most rects the least-overlap fallback reads for one chip. Past it the
// chip takes the best spot fully added up so far (its default if none).
export const OBSERVED_LABEL_FALLBACK_CHECKS = 4096;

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

// A node's box and the two points its edges use.
type ResolvedNode = { rect: LabelRect; source: XY; target: XY };

// Where AgentNode puts a handle on a box: the source at the middle of the
// bottom side in TB and of the right side in LR, the target on the opposite
// side.
const handleOnBox = (
  rect: LabelRect,
  kind: "source" | "target",
  direction: string,
): XY => {
  if (isVertical(direction)) {
    return {
      x: (rect.left + rect.right) / 2,
      y: kind === "source" ? rect.bottom : rect.top,
    };
  }
  return {
    x: kind === "source" ? rect.right : rect.left,
    y: (rect.top + rect.bottom) / 2,
  };
};

// The same handles on a node's layout box, worked out from its position.
const handlesOnLayoutBox = (
  { x, y }: XY,
  direction: string,
): Pick<ResolvedNode, "source" | "target"> =>
  isVertical(direction)
    ? {
        source: { x: x + AGENT_NODE_WIDTH / 2, y: y + AGENT_NODE_HEIGHT },
        target: { x: x + AGENT_NODE_WIDTH / 2, y },
      }
    : {
        source: { x: x + AGENT_NODE_WIDTH, y: y + AGENT_NODE_HEIGHT / 2 },
        target: { x, y: y + AGENT_NODE_HEIGHT / 2 },
      };

// Every node's box and handle points, by id, in node order: the drawn ones
// from `geometry` where it has the node, else the layout box.
function resolveNodes(
  nodes: ReadonlyArray<PlacementNode>,
  direction: string,
  geometry?: PlacementGeometry | null,
): Map<string, ResolvedNode> {
  const resolved = new Map<string, ResolvedNode>();
  nodes.forEach((node) => {
    const drawn = geometry?.get(node.id);
    if (!drawn) {
      resolved.set(node.id, {
        rect: nodeLayoutRect(node.position),
        ...handlesOnLayoutBox(node.position, direction),
      });
      return;
    }
    resolved.set(node.id, {
      rect: drawn.rect,
      source: drawn.source ?? handleOnBox(drawn.rect, "source", direction),
      target: drawn.target ?? handleOnBox(drawn.rect, "target", direction),
    });
  });
  return resolved;
}

// The handles React Flow hands an edge between two nodes: Bottom to Top in
// TB, Right to Left in LR, as AgentNode places them.
function edgeHandles(
  direction: string,
  source: ResolvedNode,
  target: ResolvedNode,
  isSelfLoop: boolean,
): ObservedOrderPathInput {
  return {
    sourceX: source.source.x,
    sourceY: source.source.y,
    targetX: target.target.x,
    targetY: target.target.y,
    sourcePosition: isVertical(direction) ? Position.Bottom : Position.Right,
    isSelfLoop,
  };
}

// The handles React Flow hands an edge between two laid-out nodes, taken on
// the edges of their layout boxes.
export function observedOrderHandles(
  direction: string,
  source: XY,
  target: XY,
  isSelfLoop: boolean,
): ObservedOrderPathInput {
  const [from, to] = [source, target].map((position) => ({
    rect: nodeLayoutRect(position),
    ...handlesOnLayoutBox(position, direction),
  }));
  return edgeHandles(direction, from, to, isSelfLoop);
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

function resolvedTopologyLabelRects(
  edges: ReadonlyArray<PlacementEdge>,
  nodes: Map<string, ResolvedNode>,
  direction: string,
): LabelRect[] {
  const rects: LabelRect[] = [];
  edges.forEach((edge) => {
    if (edge.type === "observedOrder") return;
    const size = topologyLabelSize(edge);
    const source = nodes.get(edge.source);
    const target = nodes.get(edge.target);
    if (!size || !source || !target) return;
    const handles = edgeHandles(direction, source, target, false);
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

// Where React Flow's default bezier edge puts each topology label.
export function topologyLabelRects(
  flow: PlacementFlow,
  direction: string,
  geometry?: PlacementGeometry | null,
): LabelRect[] {
  return resolvedTopologyLabelRects(
    flow.edges,
    resolveNodes(flow.nodes, direction, geometry),
    direction,
  );
}

// ---------------------------------------------------------------------------
// Measured geometry
// ---------------------------------------------------------------------------

// A handle's box relative to its node, as React Flow measures it.
export type MeasuredHandleBox = {
  position?: string;
  x?: number;
  y?: number;
  width?: number;
  height?: number;
};

// One node as AgentGraph holds it once React Flow has measured it: the
// position from the nodes state, the measured size, and the handle boxes
// from React Flow's internal node.
export type MeasuredPlacementNode = {
  id: string;
  position?: Partial<XY> | null;
  measured?: { width?: number; height?: number } | null;
  handleBounds?: {
    source?: ReadonlyArray<MeasuredHandleBox> | null;
    target?: ReadonlyArray<MeasuredHandleBox> | null;
  } | null;
};

const isFiniteNumber = (value: unknown): value is number =>
  typeof value === "number" && Number.isFinite(value);

// The point an edge leaves or enters one handle at, worked out the way React
// Flow does it: the middle of the handle box's side named by its position.
// Undefined when the box is missing or not finite.
function measuredHandlePoint(
  origin: XY,
  handle: MeasuredHandleBox | undefined,
  fallbackPosition: string,
): XY | undefined {
  if (
    !handle ||
    !isFiniteNumber(handle.x) ||
    !isFiniteNumber(handle.y) ||
    !isFiniteNumber(handle.width) ||
    !isFiniteNumber(handle.height)
  ) {
    return undefined;
  }
  const x = origin.x + handle.x;
  const y = origin.y + handle.y;
  switch (handle.position ?? fallbackPosition) {
    case Position.Top:
      return { x: x + handle.width / 2, y };
    case Position.Bottom:
      return { x: x + handle.width / 2, y: y + handle.height };
    case Position.Left:
      return { x, y: y + handle.height / 2 };
    case Position.Right:
      return { x: x + handle.width, y: y + handle.height / 2 };
    default:
      return undefined;
  }
}

// The drawn geometry of every node, or null while any node has no finite,
// positive measured size or no finite position (the layout boxes are used
// then). A node without a usable handle box gets the middle of its box side.
export function measuredPlacementGeometry(
  nodes: ReadonlyArray<MeasuredPlacementNode>,
  direction: string,
): PlacementGeometry | null {
  if (!nodes.length) return null;
  const vertical = isVertical(direction);
  const geometry = new Map<string, PlacementNodeGeometry>();
  for (const node of nodes) {
    const width = node?.measured?.width;
    const height = node?.measured?.height;
    const x = node?.position?.x;
    const y = node?.position?.y;
    if (
      !isFiniteNumber(width) ||
      !isFiniteNumber(height) ||
      width <= 0 ||
      height <= 0 ||
      !isFiniteNumber(x) ||
      !isFiniteNumber(y)
    ) {
      return null;
    }
    const origin = { x, y };
    geometry.set(node.id, {
      rect: { left: x, right: x + width, top: y, bottom: y + height },
      source: measuredHandlePoint(
        origin,
        node.handleBounds?.source?.[0],
        vertical ? Position.Bottom : Position.Right,
      ),
      target: measuredHandlePoint(
        origin,
        node.handleBounds?.target?.[0],
        vertical ? Position.Top : Position.Left,
      ),
    });
  }
  return geometry;
}

// ---------------------------------------------------------------------------
// Obstacle grid
// ---------------------------------------------------------------------------

type GridItem<T> = {
  rect: LabelRect;
  value: T;
  // The last lookup that read this item, so an item in several cells is read
  // once.
  seen: number;
};

type RectGrid<T> = {
  add: (rect: LabelRect, value: T) => void;
  remove: (value: T) => void;
  // Hands each item sharing a cell with `rect` to `visit`, once each, cell by
  // cell and then in the order added, and stops as soon as `visit` returns
  // true or `limit` items have been handed over. Returns how many were.
  scan: (
    rect: LabelRect,
    visit: (item: GridItem<T>) => boolean,
    limit?: number,
  ) => number;
};

// A uniform grid of rects, each listed in every cell it covers. Rects that
// overlap always share a cell, so a lookup reaches every rect that can
// overlap the one asked about.
function createRectGrid<T>(work: ObservedOrderLabelWork): RectGrid<T> {
  const cells = new Map<string, GridItem<T>[]>();
  const items = new Map<T, GridItem<T>>();
  let lookup = 0;

  const cellsOf = (rect: LabelRect): string[] => {
    const keys: string[] = [];
    const x0 = Math.floor(rect.left / OBSERVED_LABEL_GRID_CELL);
    const x1 = Math.floor(rect.right / OBSERVED_LABEL_GRID_CELL);
    const y0 = Math.floor(rect.top / OBSERVED_LABEL_GRID_CELL);
    const y1 = Math.floor(rect.bottom / OBSERVED_LABEL_GRID_CELL);
    for (let cx = x0; cx <= x1; cx += 1) {
      for (let cy = y0; cy <= y1; cy += 1) keys.push(`${cx},${cy}`);
    }
    return keys;
  };

  return {
    add(rect, value) {
      const item: GridItem<T> = { rect, value, seen: 0 };
      items.set(value, item);
      cellsOf(rect).forEach((key) => {
        const cell = cells.get(key);
        if (cell) cell.push(item);
        else cells.set(key, [item]);
      });
    },
    remove(value) {
      const item = items.get(value);
      if (!item) return;
      items.delete(value);
      cellsOf(item.rect).forEach((key) => {
        const cell = cells.get(key);
        if (cell) cells.set(key, cell.filter((other) => other !== item));
      });
    },
    scan(rect, visit, limit = Infinity) {
      lookup += 1;
      work.queries += 1;
      let visited = 0;
      for (const key of cellsOf(rect)) {
        work.cellVisits += 1;
        for (const item of cells.get(key) ?? []) {
          if (item.seen !== lookup) {
            if (visited >= limit) return visited;
            item.seen = lookup;
            visited += 1;
            work.obstacleChecks += 1;
            if (visit(item)) return visited;
          }
        }
      }
      return visited;
    },
  };
}

// Up to `limit` items of `grid` other than `skip` that `rect` overlaps. The
// lookup stops as soon as it has found `limit` of them.
function overlapping<T>(
  grid: RectGrid<T>,
  rect: LabelRect,
  limit: number,
  skip?: T,
): GridItem<T>[] {
  const found: GridItem<T>[] = [];
  grid.scan(rect, (other) => {
    if (other.value !== skip && rectsOverlap(rect, other.rect)) {
      found.push(other);
    }
    return found.length >= limit;
  });
  return found;
}

// Whether `rect` overlaps any item of `grid` other than `skip`.
const overlapsAny = <T>(grid: RectGrid<T>, rect: LabelRect, skip?: T) =>
  overlapping(grid, rect, 1, skip).length > 0;

// ---------------------------------------------------------------------------
// Candidates
// ---------------------------------------------------------------------------

type Candidate = {
  // null: the default spot.
  placement: ObservedOrderLabelPlacement | null;
  rect: LabelRect;
  // Whether the rect covers a node box or a topology label.
  blocked: boolean;
};

// One chip's spots, built on demand: `items` holds the ones built so far,
// best first, and `more` builds the next batch, returning false when there
// are no more.
type CandidateList = { items: Candidate[]; more: () => boolean };

type Entry = { id: string; candidates: CandidateList };

// One labelled observed edge: its curve and the width of its chip.
type Chip = { id: string; curve: ObservedOrderCurve; width: number };

// Every spot tried for one chip, best first: the default spot, then each
// touching offset at every t (nearest the default t first), then the
// standoff ring the same way, then the spots against each topology label the
// curve runs through. Only the default is built up front; the rest are built
// one point of the curve at a time, when asked for.
function chipCandidates(
  curve: ObservedOrderCurve,
  width: number,
  fixed: RectGrid<number>,
  topologyLabels: RectGrid<number>,
  work: ObservedOrderLabelWork,
): CandidateList {
  const height = OBSERVED_LABEL_HEIGHT;
  const items: Candidate[] = [];
  const make = (
    placement: ObservedOrderLabelPlacement | null,
    x: number,
    y: number,
  ) => {
    if (items.length >= OBSERVED_LABEL_CANDIDATE_LIMIT) return;
    const rect = rectAround(x, y, width, height);
    work.candidates += 1;
    items.push({ placement, rect, blocked: overlapsAny(fixed, rect) });
  };
  make(null, curve.labelX, curve.labelY);

  let points: Array<{ t: number; point: [number, number] }> | null = null;
  const curvePoints = () => {
    if (!points) {
      const steps: number[] = [];
      for (let i = 1; i < CURVE_STEPS; i += 1) steps.push(i / CURVE_STEPS);
      const fromDefault = (t: number) => Math.abs(t - curve.labelT);
      steps.sort((a, b) => fromDefault(a) - fromDefault(b) || a - b);
      points = steps.map((t) => ({
        t,
        point: pointOnObservedOrderCurve(curve.points, t),
      }));
    }
    return points;
  };

  // 0: touching spots, 1: the standoff ring, 2: the last resort, 3: done.
  let phase = 0;
  // The next point of the curve, by index into curvePoints().
  let next = 0;
  const gap = OBSERVED_LABEL_MAX_PATH_GAP;
  const more = (): boolean => {
    const all = curvePoints();
    while (phase < 3 && items.length < OBSERVED_LABEL_CANDIDATE_LIMIT) {
      if (next >= all.length) {
        phase += 1;
        next = 0;
      } else {
        const { t, point } = all[next];
        const [x, y] = point;
        next += 1;
        const before = items.length;
        if (phase < 2) {
          const offsets = phase === 0 ? TOUCHING_OFFSETS : STANDOFF_OFFSETS;
          offsets.forEach(([ox, oy, gx, gy]) => {
            const dx = ox * (width / 2 + gx * gap);
            const dy = oy * (height / 2 + gy * gap);
            make({ t, dx, dy }, x + dx, y + dy);
          });
        } else {
          // The last resort, for a topology label on the curve that reaches
          // further than the gap either side of it (a two-digit count, or a
          // count with its cost, on a straight edge): the chip set against
          // each side of that label in turn, level with the point on the
          // curve.
          // A point lies in one cell, whose labels come in index order.
          const labelsHere: LabelRect[] = [];
          topologyLabels.scan(rectAround(x, y, 0, 0), ({ rect: label }) => {
            if (rectContains(label, x, y)) labelsHere.push(label);
            return false;
          });
          labelsHere.forEach((label) => {
            const sides: ReadonlyArray<readonly [number, number]> = [
              [label.right + width / 2 - x, 0],
              [label.left - width / 2 - x, 0],
              [0, label.bottom + height / 2 - y],
              [0, label.top - height / 2 - y],
            ];
            sides.forEach(([dx, dy]) => {
              make({ t, dx, dy }, x + dx, y + dy);
            });
          });
        }
        if (items.length > before) return true;
      }
    }
    return false;
  };
  return { items, more };
}

// The spot at `index`, building spots up to it if needed; undefined past the
// last one.
function candidateAt(
  list: CandidateList,
  index: number,
): Candidate | undefined {
  while (list.items.length <= index) {
    if (!list.more()) return undefined;
  }
  return list.items[index];
}

// ---------------------------------------------------------------------------
// Placement
// ---------------------------------------------------------------------------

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
//
// `geometry` gives drawn node boxes and handle points (see the top of this
// file); `work`, when given, is added to with what the pass did.
export function placeObservedOrderLabels(
  flow: PlacementFlow,
  direction: string,
  geometry: PlacementGeometry | null = null,
  work: ObservedOrderLabelWork = createObservedOrderLabelWork(),
): Record<string, ObservedOrderLabelPlacement> {
  // Most graphs (Structure, or no repeated step) have no chip: stop before
  // building anything.
  const hasChip = flow.edges.some(
    (edge) =>
      edge.type === "observedOrder" &&
      observedOrderLabel(edge.data?.transition_count ?? 1) !== null,
  );
  if (!hasChip) return {};

  const nodes = resolveNodes(flow.nodes, direction, geometry);

  const chips: Chip[] = [];
  flow.edges.forEach((edge) => {
    if (edge.type !== "observedOrder") return;
    const label = observedOrderLabel(edge.data?.transition_count ?? 1);
    const source = nodes.get(edge.source);
    const target = nodes.get(edge.target);
    if (!label || !source || !target) return;
    chips.push({
      id: edge.id,
      width: observedOrderLabelWidth(label),
      curve: observedOrderEdgeCurve(
        edgeHandles(direction, source, target, edge.source === edge.target),
      ),
    });
  });
  work.chips += chips.length;
  if (!chips.length) return {};

  // The fixed rects, added node boxes first, then topology labels.
  const fixed = createRectGrid<number>(work);
  let order = 0;
  nodes.forEach(({ rect }) => {
    fixed.add(rect, order);
    order += 1;
  });
  const topologyLabels = createRectGrid<number>(work);
  resolvedTopologyLabelRects(flow.edges, nodes, direction).forEach(
    (rect, index) => {
      fixed.add(rect, order);
      order += 1;
      topologyLabels.add(rect, index);
    },
  );

  const entries: Entry[] = chips.map((chip) => ({
    id: chip.id,
    candidates: chipCandidates(
      chip.curve,
      chip.width,
      fixed,
      topologyLabels,
      work,
    ),
  }));
  const entryById = new Map(entries.map((entry) => [entry.id, entry]));

  // The chips placed so far, by edge id, and a grid of their rects.
  const chosen = new Map<string, Candidate>();
  const placed = createRectGrid<string>(work);
  const choose = (id: string, candidate: Candidate) => {
    placed.remove(id);
    chosen.set(id, candidate);
    placed.add(candidate.rect, id);
  };

  // Clear of fixed rects, of every chosen chip but `skip`, and of `extra`.
  const isClear = (
    candidate: Candidate,
    skip?: string,
    extra?: LabelRect,
  ): boolean => {
    if (candidate.blocked) return false;
    if (extra && rectsOverlap(candidate.rect, extra)) return false;
    return !overlapsAny(placed, candidate.rect, skip);
  };

  const pending: Entry[] = [];
  entries.forEach((entry) => {
    const [initial] = entry.candidates.items;
    if (isClear(initial)) {
      choose(entry.id, initial);
      work.defaultClear += 1;
    } else {
      pending.push(entry);
    }
  });

  const firstClear = (entry: Entry): Candidate | undefined => {
    for (let i = 0; ; i += 1) {
      const candidate = candidateAt(entry.candidates, i);
      if (!candidate || isClear(candidate)) return candidate;
    }
  };

  const repair = (entry: Entry): boolean => {
    // Nothing is placed or moved until a repair succeeds, so each blocker's
    // spots that are clear of everything but the chip being repaired are
    // worked out once per repair, in order.
    const freeSpots = new Map<string, Candidate[]>();
    const freeSpotsOf = (blockerId: string): Candidate[] => {
      const known = freeSpots.get(blockerId);
      if (known) return known;
      const spots: Candidate[] = [];
      const list = entryById.get(blockerId)?.candidates;
      if (list) {
        for (let i = 0; ; i += 1) {
          const other = candidateAt(list, i);
          if (!other) break;
          if (isClear(other, blockerId)) spots.push(other);
        }
      }
      freeSpots.set(blockerId, spots);
      return spots;
    };

    let attempts = 0;
    for (let i = 0; ; i += 1) {
      const candidate = candidateAt(entry.candidates, i);
      if (!candidate || attempts >= OBSERVED_LABEL_REPAIR_ATTEMPTS) {
        return false;
      }
      if (!candidate.blocked) {
        // Two are enough to know there is more than one.
        const blockers = overlapping(placed, candidate.rect, 2);
        if (blockers.length === 1) {
          attempts += 1;
          const blockerId = blockers[0].value;
          const moved = freeSpotsOf(blockerId).find(
            (other) => !rectsOverlap(other.rect, candidate.rect),
          );
          if (moved) {
            choose(blockerId, moved);
            choose(entry.id, candidate);
            return true;
          }
        }
      }
    }
  };

  // Only reached after firstClear has run through every spot, so all of the
  // chip's spots are built. A spot's overlap is added up only until it
  // cannot beat the best so far, and the chip reads at most
  // OBSERVED_LABEL_FALLBACK_CHECKS rects. The spot being added up when that
  // budget runs out is not taken, so the chip keeps the best spot fully
  // added up before it.
  const leastOverlap = (entry: Entry): Candidate => {
    const { items } = entry.candidates;
    let best = items[0];
    let bestCost = Infinity;
    let budget = OBSERVED_LABEL_FALLBACK_CHECKS;
    // The spot being added up and its overlap so far.
    let rect = best.rect;
    let cost = 0;
    const addOverlap = (other: { rect: LabelRect }) => {
      cost += overlapArea(rect, other.rect);
      return cost >= bestCost;
    };
    for (const candidate of items) {
      rect = candidate.rect;
      cost = 0;
      budget -= fixed.scan(rect, addOverlap, budget);
      if (cost < bestCost && budget > 0) {
        budget -= placed.scan(rect, addOverlap, budget);
      }
      if (budget <= 0) break;
      if (cost < bestCost) {
        best = candidate;
        bestCost = cost;
      }
    }
    work.fallbackChecks += OBSERVED_LABEL_FALLBACK_CHECKS - budget;
    return best;
  };

  pending.forEach((entry) => {
    const free = firstClear(entry);
    if (free) {
      choose(entry.id, free);
      return;
    }
    if (repair(entry)) return;
    work.fallbacks += 1;
    choose(entry.id, leastOverlap(entry));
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
>(
  flow: PlacementFlow<N, E>,
  direction: string,
  geometry: PlacementGeometry | null = null,
): PlacementFlow<N, E> {
  const placements = placeObservedOrderLabels(flow, direction, geometry);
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
