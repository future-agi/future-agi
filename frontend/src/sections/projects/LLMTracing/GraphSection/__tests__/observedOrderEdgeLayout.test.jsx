import { describe, expect, it } from "vitest";
import { Position } from "@xyflow/react";
import { buildFlowData } from "../AgentGraph";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  LAYOUT_NODESEP,
  STOP_GAP_LR,
  STOP_GAP_TB,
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

// Per direction: the rank axis and the cross axis, the node box along each,
// Stop's expected gap and the room the arcs are sized for.
const LAYOUTS = {
  TB: {
    main: "y",
    cross: "x",
    mainSize: AGENT_NODE_HEIGHT,
    crossSize: AGENT_NODE_WIDTH,
    stopGap: STOP_GAP_TB,
    room: OBSERVED_TB_ARC_ROOM,
  },
  LR: {
    main: "x",
    cross: "y",
    mainSize: AGENT_NODE_WIDTH,
    crossSize: AGENT_NODE_HEIGHT,
    stopGap: STOP_GAP_LR,
    room: OBSERVED_LR_ARC_ROOM,
  },
};

const layOut = (direction) =>
  Object.fromEntries(
    buildFlowData(GRAPH, direction).nodes.map((n) => [n.id, n.position]),
  );

// The handles React Flow hands an edge between two laid-out AgentNodes,
// taken at the edges of the layout box.
const handles = (direction, source, target) =>
  direction === "TB"
    ? {
        sourceX: source.x + AGENT_NODE_WIDTH / 2,
        sourceY: source.y + AGENT_NODE_HEIGHT,
        targetX: target.x + AGENT_NODE_WIDTH / 2,
        targetY: target.y,
        sourcePosition: Position.Bottom,
        isSelfLoop: false,
      }
    : {
        sourceX: source.x + AGENT_NODE_WIDTH,
        sourceY: source.y + AGENT_NODE_HEIGHT / 2,
        targetX: target.x,
        targetY: target.y + AGENT_NODE_HEIGHT / 2,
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
      const { main, cross, mainSize, crossSize, stopGap, room } =
        LAYOUTS[direction];
      const at = layOut(direction);
      const rowEnd = at["tool:a"][main] + mainSize;

      expect(at["tool:b"][main]).toBe(at["tool:a"][main]);
      expect(at.__end__[main] - rowEnd).toBe(stopGap);
      expect(at.__end__[main] - rowEnd).toBeGreaterThanOrEqual(room);
      const rootEnd = at["agent:root"][main] + mainSize;
      expect(at["tool:a"][main] - rootEnd).toBeGreaterThanOrEqual(room);
      // The geometry tests take this as the smallest sibling spacing.
      const spacing = Math.abs(at["tool:b"][cross] - at["tool:a"][cross]);
      expect(spacing).toBeGreaterThanOrEqual(crossSize + LAYOUT_NODESEP);
    },
  );

  it.each(["TB", "LR"])(
    "%s: A->B and B->A labels between the siblings stay apart and short of Stop",
    (direction) => {
      const { main } = LAYOUTS[direction];
      const at = layOut(direction);
      const label = (source, target) => {
        const input = handles(direction, at[source], at[target]);
        return labelBox(observedOrderEdgePath(input));
      };
      const forward = label("tool:a", "tool:b");
      const back = label("tool:b", "tool:a");

      expect(boxesIntersect(forward, back)).toBe(false);
      // The far edge of each label, plus the clearance, stops short of Stop.
      const stopEdge = at.__end__[main];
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
      const nodeBox = (id) => ({
        x: [at[id].x, at[id].x + AGENT_NODE_WIDTH],
        y: [at[id].y, at[id].y + AGENT_NODE_HEIGHT],
      });
      const nodes = [nodeBox("tool:a"), nodeBox("tool:b")];

      [label("tool:a", "tool:b"), label("tool:b", "tool:a")].forEach((box) => {
        nodes.forEach((node) => {
          expect(boxesIntersect(box, node)).toBe(false);
        });
      });
    },
  );
});
