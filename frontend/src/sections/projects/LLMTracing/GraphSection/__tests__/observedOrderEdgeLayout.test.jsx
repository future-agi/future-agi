import { describe, expect, it } from "vitest";
import { Position } from "@xyflow/react";
import { buildFlowData } from "../AgentGraph";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  LAYOUT_NODESEP,
  SENTINEL_HEIGHT,
  SENTINEL_WIDTH,
  layoutRanksep,
} from "../agentGraphLayout";
import {
  OBSERVED_ARC_CLEARANCE,
  OBSERVED_LABEL_HEIGHT,
  OBSERVED_LABEL_WIDTH,
  OBSERVED_LR_ARC_ROOM,
  OBSERVED_TB_ARC_ROOM,
  observedOrderEdgePath,
} from "../observedOrderEdgePath";

// The observed-order U arcs are sized against agentGraphLayout.ts. These
// tests lay a real graph out with buildFlowData and check that the room the
// arcs assume past a row is there, and that the labels of A->B and B->A
// between laid-out siblings stay apart and short of the Stop pill.

const node = (id, type = "agent") => ({
  id,
  name: id,
  type,
  span_count: 1,
  avg_latency_ms: 10,
  total_tokens: 2,
  total_cost: 0.01,
  error_count: 0,
  trace_count: 1,
});

const edge = (source, target) => ({
  source,
  target,
  transition_count: 1,
  avg_latency_ms: 10,
  total_tokens: 2,
  total_cost: 0.01,
  error_count: 0,
  trace_count: 1,
  is_self_loop: false,
});

// Start -> root -> two leaf siblings -> Stop. The siblings form the last row,
// so Stop sits right past them.
const GRAPH = {
  nodes: [
    node("__start__", "start"),
    node("agent:root"),
    node("tool:a", "tool"),
    node("tool:b", "tool"),
    node("__end__", "end"),
  ],
  edges: [
    edge("__start__", "agent:root"),
    edge("agent:root", "tool:a"),
    edge("agent:root", "tool:b"),
    edge("tool:a", "__end__"),
    edge("tool:b", "__end__"),
  ],
};

// Per direction: the rank axis and the cross axis, the AgentNode box along
// each, the Start / Stop box along the rank axis (SENTINEL_*), the gap
// placeStop leaves before Stop and the room the arcs are sized for. The gap
// is one ranksep (layoutRanksep, agentGraphLayout.ts:22-23): 50 px in TB
// (LAYOUT_RANKSEP_TB, :17) and 80 px in LR (LAYOUT_RANKSEP_LR, :16).
const LAYOUTS = {
  TB: {
    main: "y",
    cross: "x",
    mainSize: AGENT_NODE_HEIGHT,
    crossSize: AGENT_NODE_WIDTH,
    sentinelSize: SENTINEL_HEIGHT,
    ranksep: layoutRanksep("TB"),
    room: OBSERVED_TB_ARC_ROOM,
  },
  LR: {
    main: "x",
    cross: "y",
    mainSize: AGENT_NODE_WIDTH,
    crossSize: AGENT_NODE_HEIGHT,
    sentinelSize: SENTINEL_WIDTH,
    ranksep: layoutRanksep("LR"),
    room: OBSERVED_LR_ARC_ROOM,
  },
};

const layOut = (direction) =>
  Object.fromEntries(
    buildFlowData(GRAPH, direction).nodes.map((n) => [n.id, n.position]),
  );

// buildFlowData returns dagre's box centres (AgentGraph.jsx:747-756) and
// React Flow centres each node on its position (NODE_ORIGIN [0.5, 0.5],
// AgentGraph.jsx:668 and :1291), so a box runs half its size either side of
// the position along each axis.
const near = (position, axis, size) => position[axis] - size / 2;
const far = (position, axis, size) => position[axis] + size / 2;

// The handles React Flow hands an edge between two laid-out AgentNodes: the
// middle of the source's bottom (TB) or right (LR) side, and the middle of
// the target's top or left side (AgentNode handles, AgentGraph.jsx:504-517).
const handles = (direction, source, target) =>
  direction === "TB"
    ? {
        sourceX: source.x,
        sourceY: source.y + AGENT_NODE_HEIGHT / 2,
        targetX: target.x,
        targetY: target.y - AGENT_NODE_HEIGHT / 2,
        sourcePosition: Position.Bottom,
        isSelfLoop: false,
      }
    : {
        sourceX: source.x + AGENT_NODE_WIDTH / 2,
        sourceY: source.y,
        targetX: target.x - AGENT_NODE_WIDTH / 2,
        targetY: target.y,
        sourcePosition: Position.Right,
        isSelfLoop: false,
      };

const labelBox = ({ labelX, labelY }) => ({
  x: [labelX - OBSERVED_LABEL_WIDTH / 2, labelX + OBSERVED_LABEL_WIDTH / 2],
  y: [labelY - OBSERVED_LABEL_HEIGHT / 2, labelY + OBSERVED_LABEL_HEIGHT / 2],
});

const boxesIntersect = (a, b) =>
  a.x[0] < b.x[1] && b.x[0] < a.x[1] && a.y[0] < b.y[1] && b.y[0] < a.y[1];

describe("the room past a row that the observed-order arcs assume", () => {
  it.each(["TB", "LR"])(
    "%s: Stop and the next rank sit at least that far past the row",
    (direction) => {
      const { main, cross, mainSize, crossSize, sentinelSize, ranksep, room } =
        LAYOUTS[direction];
      const at = layOut(direction);

      // Positions are centres. Every gap below compares two positions, so it
      // holds under any shift of the whole drawing; this anchor is what pins
      // centres. dagre's translateGraph moves the drawing so its nearest box
      // edge sits at the graph margin, 0 here (layoutGraph sets no marginx or
      // marginy, AgentGraph.jsx:721-726), and Start is alone on the first
      // rank, so Start's box begins at 0 on the rank axis. This rests on
      // dagre's own behaviour, not on code in this repo; CI is the proof. The
      // old top-left placement moved every node back by half an AgentNode
      // (AGENT_NODE_HEIGHT / 2 in TB, AGENT_NODE_WIDTH / 2 in LR), which puts
      // this edge at -22 px in TB and -70 px in LR.
      expect(near(at.__start__, main, sentinelSize)).toBeCloseTo(0);

      const rowEnd = far(at["tool:a"], main, mainSize);
      const stopStart = near(at.__end__, main, sentinelSize);
      expect(at["tool:b"][main]).toBe(at["tool:a"][main]);
      // placeStop centres Stop one ranksep plus half its own box past the
      // row's far edge (AgentGraph.jsx:689-691), so its box starts one
      // ranksep past the row.
      expect(stopStart - rowEnd).toBeCloseTo(ranksep);
      expect(stopStart - rowEnd).toBeGreaterThanOrEqual(room);
      const rootEnd = far(at["agent:root"], main, mainSize);
      const rowStart = near(at["tool:a"], main, mainSize);
      expect(rowStart - rootEnd).toBeGreaterThanOrEqual(room);
      // The geometry tests take this as the smallest sibling spacing.
      const spacing = Math.abs(at["tool:b"][cross] - at["tool:a"][cross]);
      expect(spacing).toBeGreaterThanOrEqual(crossSize + LAYOUT_NODESEP);
    },
  );

  it.each(["TB", "LR"])(
    "%s: A->B and B->A labels between the siblings stay apart and short of Stop",
    (direction) => {
      const { main, sentinelSize } = LAYOUTS[direction];
      const at = layOut(direction);
      const label = (source, target) => {
        const input = handles(direction, at[source], at[target]);
        return labelBox(observedOrderEdgePath(input));
      };
      const forward = label("tool:a", "tool:b");
      const back = label("tool:b", "tool:a");

      expect(boxesIntersect(forward, back)).toBe(false);
      // The far edge of each label, plus the clearance, stops short of the
      // near edge of Stop's box (Stop's position is its centre).
      const stopEdge = near(at.__end__, main, sentinelSize);
      [forward, back].forEach((box) => {
        expect(box[main][1] + OBSERVED_ARC_CLEARANCE).toBeLessThan(stopEdge);
      });
    },
  );

  it.each(["TB", "LR"])(
    "%s: A->B and B->A labels between the siblings stay off both nodes",
    (direction) => {
      const at = layOut(direction);
      const label = (source, target) => {
        const input = handles(direction, at[source], at[target]);
        return labelBox(observedOrderEdgePath(input));
      };
      // The AgentNode layout box, centred on the node's position.
      const nodeBox = (id) => {
        const { x, y } = at[id];
        return {
          x: [x - AGENT_NODE_WIDTH / 2, x + AGENT_NODE_WIDTH / 2],
          y: [y - AGENT_NODE_HEIGHT / 2, y + AGENT_NODE_HEIGHT / 2],
        };
      };
      const nodes = [nodeBox("tool:a"), nodeBox("tool:b")];

      [label("tool:a", "tool:b"), label("tool:b", "tool:a")].forEach((box) => {
        nodes.forEach((node) => {
          expect(boxesIntersect(box, node)).toBe(false);
        });
      });
    },
  );
});
