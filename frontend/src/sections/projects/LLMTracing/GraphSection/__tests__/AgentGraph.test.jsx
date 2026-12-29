import React from "react";
import { render, screen, within } from "@testing-library/react";
import { createTheme } from "@mui/material/styles";
import { MarkerType } from "@xyflow/react";
import { describe, expect, it, vi } from "vitest";
import AgentGraph, {
  AgentNode,
  AggregateMemberCount,
  buildFlowData,
  collapsedGraphNotice,
} from "../AgentGraph";
import { AGGREGATION_POLLING_PAUSED_MESSAGE } from "src/utils/queryReadState";
import { action } from "src/theme/palette";
import {
  buildObservedOrderEdges,
  buildTraceGraph,
} from "src/components/traceDetail/buildTraceGraph";

import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  SENTINEL_HEIGHT,
  SENTINEL_WIDTH,
  layoutRanksep,
} from "../agentGraphLayout";

// The props AgentGraph last handed React Flow.
const reactFlowProps = vi.hoisted(() => ({ last: null }));

// Handle needs a React Flow store and node id, so it is stubbed to let
// AgentNode render on its own. ReactFlow is wrapped only to record its props
// and still renders the real component. Everything else stays real; no test
// here queries handles or edges in the DOM.
vi.mock("@xyflow/react", async (importOriginal) => {
  const actual = await importOriginal();
  const { createElement } = await import("react");
  return {
    ...actual,
    Handle: () => null,
    ReactFlow: (props) => {
      reactFlowProps.last = props;
      return createElement(actual.ReactFlow, props);
    },
  };
});

const canonicalNode = (id, type = "agent", metrics = {}) => ({
  id,
  name: id.split(":").at(-1),
  type,
  span_count: 1,
  avg_latency_ms: 10,
  total_tokens: 2,
  total_cost: 0.01,
  error_count: 0,
  trace_count: 1,
  ...metrics,
});

const canonicalEdge = (source, target, metrics = {}) => ({
  source,
  target,
  transition_count: 1,
  avg_latency_ms: 10,
  total_tokens: 2,
  total_cost: 0.01,
  error_count: 0,
  trace_count: 1,
  is_self_loop: source === target,
  ...metrics,
});

const dataById = (result, id) => result.nodes.find((n) => n.id === id)?.data;

describe("buildFlowData canonical graph contract", () => {
  it("preserves canonical snake_case metrics without aliases", () => {
    const node = canonicalNode("llm:openai_chat", "llm", {
      span_count: 5,
      avg_latency_ms: 800,
      total_tokens: 2250,
      total_cost: 0.06,
    });

    const data = dataById(buildFlowData({ nodes: [node], edges: [] }), node.id);

    expect(data).toEqual(expect.objectContaining(node));
  });

  it.each([
    ["missing graph", null],
    ["missing arrays", {}],
    [
      "missing node metrics",
      { nodes: [{ id: "tool:noop", name: "noop", type: "tool" }], edges: [] },
    ],
    [
      "legacy camelCase node metrics",
      {
        nodes: [
          {
            id: "tool:noop",
            name: "noop",
            type: "tool",
            spanCount: 1,
            avgLatencyMs: 10,
          },
        ],
        edges: [],
      },
    ],
    [
      "missing edge metrics",
      {
        nodes: [canonicalNode("agent:a"), canonicalNode("tool:b", "tool")],
        edges: [{ source: "agent:a", target: "tool:b" }],
      },
    ],
    [
      "unknown edge endpoint",
      {
        nodes: [canonicalNode("agent:a")],
        edges: [canonicalEdge("agent:a", "tool:missing")],
      },
    ],
  ])("rejects %s instead of defaulting values", (_, graph) => {
    expect(() => buildFlowData(graph)).toThrow();
  });

  it("accepts a canonical empty graph", () => {
    expect(buildFlowData({ nodes: [], edges: [] })).toEqual({
      nodes: [],
      edges: [],
    });
  });

  it("accepts disclosed inexact trace counts on folded nodes and edges", () => {
    const graph = buildFlowData({
      nodes: [
        canonicalNode("aggregate:other", "aggregate", {
          trace_count: null,
          trace_count_exact: false,
        }),
      ],
      edges: [
        canonicalEdge("aggregate:other", "aggregate:other", {
          trace_count: null,
          trace_count_exact: false,
        }),
      ],
    });

    expect(graph.nodes[0].data).toEqual(
      expect.objectContaining({ trace_count: null, trace_count_exact: false }),
    );
    expect(graph.edges).toHaveLength(1);
  });

  it.each([undefined, true])(
    "rejects a null trace count unless exactness is explicitly false (%s)",
    (traceCountExact) => {
      expect(() =>
        buildFlowData({
          nodes: [
            canonicalNode("aggregate:other", "aggregate", {
              trace_count: null,
              trace_count_exact: traceCountExact,
            }),
          ],
          edges: [],
        }),
      ).toThrow("inexact trace_count without disclosure");
    },
  );

  it("uses graph edges rather than substituting path edges", () => {
    const graph = buildFlowData({
      nodes: [
        canonicalNode("chain:root", "chain"),
        canonicalNode("chain:query", "chain"),
        canonicalNode("retriever:lookup", "retriever"),
      ],
      edges: [
        canonicalEdge("chain:root", "chain:query"),
        canonicalEdge("chain:root", "retriever:lookup"),
      ],
      path_edges: [
        canonicalEdge("chain:root", "chain:query", {
          ordering_basis: "observed_start_order",
        }),
        canonicalEdge("chain:query", "retriever:lookup", {
          transition_count: 3,
          ordering_basis: "observed_start_order",
        }),
      ],
    });

    expect(
      graph.edges.map(({ source, target }) => `${source}->${target}`),
    ).toEqual(["chain:root->chain:query", "chain:root->retriever:lookup"]);
  });

  it("does not replace an explicitly empty graph with path edges", () => {
    const graph = buildFlowData({
      nodes: [
        canonicalNode("chain:root", "chain"),
        canonicalNode("tool:child", "tool"),
      ],
      edges: [],
      path_edges: [
        canonicalEdge("chain:root", "tool:child", {
          ordering_basis: "observed_start_order",
        }),
      ],
    });

    expect(graph.edges).toEqual([]);
  });

  it("retains forks, joins, back edges, and self-loops", () => {
    const graph = buildFlowData({
      nodes: [
        canonicalNode("agent:root"),
        canonicalNode("tool:left", "tool"),
        canonicalNode("tool:right", "tool"),
        canonicalNode("llm:join", "llm"),
      ],
      edges: [
        canonicalEdge("agent:root", "tool:left"),
        canonicalEdge("agent:root", "tool:right"),
        canonicalEdge("tool:left", "llm:join"),
        canonicalEdge("tool:right", "llm:join"),
        canonicalEdge("llm:join", "tool:left"),
        canonicalEdge("tool:left", "tool:left"),
      ],
    });

    expect(graph.edges).toHaveLength(6);
    expect(
      graph.edges.find(
        (edge) => edge.source === "tool:left" && edge.target === "tool:left",
      ),
    ).toEqual(expect.objectContaining({ animated: true }));
    graph.nodes.forEach((node) => {
      expect(Number.isFinite(node.position.x)).toBe(true);
      expect(Number.isFinite(node.position.y)).toBe(true);
    });
  });
});

// ---------------------------------------------------------------------------
// TH-4321: same-level (parallel) nodes must render on one level.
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

// The screenshot on TH-4321: an agent fans out to independent steps, one of
// which (response_generation) has its own nested work.
const screenshotTrace = () => [
  traceSpan("agent", "Agent", "agent", 0, 10, [
    traceSpan("ip", "input_processing", "chain", 1, 3),
    traceSpan("ic", "intent_classification", "llm", 1.2, 3.5),
    traceSpan("qc", "quality_check", "unknown", 1.4, 4),
    traceSpan("rg", "response_generation", "chain", 1.5, 9, [
      traceSpan("pb", "prompt_building", "chain", 2, 3, [
        traceSpan("gen", "generate", "llm", 2.1, 2.9),
      ]),
    ]),
  ]),
];

const SAME_LEVEL = [
  "chain:input_processing",
  "llm:intent_classification",
  "unknown:quality_check",
  "chain:response_generation",
];

// Coordinate along the layout's rank axis: y for TB, x for LR.
const rankCoordinates = (flow, direction) =>
  Object.fromEntries(
    flow.nodes.map((node) => [
      node.id,
      direction === "TB" ? node.position.y : node.position.x,
    ]),
  );

// Deterministic pseudo-random span trees (no Math.random in tests).
const makeRng = (seed) => {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(state, 1664525) + 1013904223) >>> 0;
    return state / 2 ** 32;
  };
};

const randomTrace = (seed) => {
  const rng = makeRng(seed);
  const depthByNodeId = {};
  let counter = 0;
  const build = (depth) => {
    const index = counter;
    counter += 1;
    const name = `step_${index}`;
    depthByNodeId[`chain:${name}`] = depth;
    const childCount =
      depth >= 4 || counter > 24 ? 0 : Math.floor(rng() * (depth ? 4 : 5));
    const children = [];
    for (let i = 0; i < childCount; i += 1) children.push(build(depth + 1));
    return traceSpan(`s${index}`, name, "chain", depth, depth + 1, children);
  };
  const roots = [build(0)];
  if (rng() < 0.3) roots.push(build(0));
  return { trace: roots, depthByNodeId };
};

// Span trees whose leaves often reuse one LLM or tool name, as real agents
// do (every call of ChatOpenAI groups into one node). Internal spans keep
// unique names, so the grouped graph stays acyclic.
const SHARED_LEAVES = [
  ["llm", "ChatOpenAI"],
  ["tool", "web_search"],
];

const randomSharedLeafTrace = (seed) => {
  const rng = makeRng(seed);
  let counter = 0;
  const build = (depth) => {
    const index = counter;
    counter += 1;
    const childCount =
      depth >= 4 || counter > 24 ? 0 : Math.floor(rng() * (depth ? 4 : 5));
    if (childCount === 0 && depth > 0 && rng() < 0.6) {
      const [type, name] = SHARED_LEAVES[Math.floor(rng() * 2)];
      return traceSpan(`s${index}`, name, type, depth, depth + 1);
    }
    const children = [];
    for (let i = 0; i < childCount; i += 1) children.push(build(depth + 1));
    return traceSpan(
      `s${index}`,
      `step_${index}`,
      "chain",
      depth,
      depth + 1,
      children,
    );
  };
  return [build(0)];
};

// Level each recorded node should sit on: one past its deepest recorded
// parent (roots at 0). Sentinels are ignored.
const expectedLevels = (graph) => {
  const isSentinel = (id) => id === "__start__" || id === "__end__";
  const ids = graph.nodes
    .map((node) => node.id)
    .filter((id) => !isSentinel(id));
  const edges = graph.edges.filter(
    (edge) =>
      !isSentinel(edge.source) &&
      !isSentinel(edge.target) &&
      edge.source !== edge.target,
  );
  const indegree = Object.fromEntries(ids.map((id) => [id, 0]));
  edges.forEach((edge) => {
    indegree[edge.target] += 1;
  });
  const level = Object.fromEntries(ids.map((id) => [id, 0]));
  const queue = ids.filter((id) => indegree[id] === 0);
  for (let i = 0; i < queue.length; i += 1) {
    const source = queue[i];
    edges
      .filter((edge) => edge.source === source)
      .forEach((edge) => {
        level[edge.target] = Math.max(level[edge.target], level[source] + 1);
        indegree[edge.target] -= 1;
        if (indegree[edge.target] === 0) queue.push(edge.target);
      });
  }
  expect(queue).toHaveLength(ids.length);
  return level;
};

const expectRowsFollowLevels = (flow, levels) => {
  const at = rankCoordinates(flow, "TB");
  const rowByLevel = new Map();
  Object.entries(levels).forEach(([id, level]) => {
    if (!rowByLevel.has(level)) rowByLevel.set(level, at[id]);
    expect({ id, row: at[id] }).toEqual({ id, row: rowByLevel.get(level) });
  });
  const sorted = [...rowByLevel.keys()].sort((a, b) => a - b);
  sorted.slice(1).forEach((level, index) => {
    expect(rowByLevel.get(level)).toBeGreaterThan(
      rowByLevel.get(sorted[index]),
    );
  });
};

describe("buildFlowData keeps same-level nodes on one level (TH-4321)", () => {
  it.each(["TB", "LR"])(
    "draws the screenshot's parallel steps on one level directly after their parent (%s)",
    (direction) => {
      const flow = buildFlowData(buildTraceGraph(screenshotTrace()), direction);
      const at = rankCoordinates(flow, direction);

      const levels = new Set(SAME_LEVEL.map((id) => at[id]));
      expect(levels.size).toBe(1);
      const [siblingLevel] = levels;

      expect(at["agent:Agent"]).toBeLessThan(siblingLevel);
      expect(at["chain:prompt_building"]).toBeGreaterThan(siblingLevel);
      expect(at["llm:generate"]).toBeGreaterThan(at["chain:prompt_building"]);
      // Stop still closes the graph below its deepest node.
      expect(at.__end__).toBeGreaterThan(at["llm:generate"]);
    },
  );

  it("places a leaf sibling on its parent's next level, not on the Stop row", () => {
    const sentinel = (id, type) =>
      canonicalNode(id, type, {
        span_count: 0,
        avg_latency_ms: 0,
        total_tokens: 0,
        total_cost: 0,
      });
    const flow = buildFlowData(
      {
        nodes: [
          sentinel("__start__", "start"),
          canonicalNode("agent:root"),
          canonicalNode("tool:lookup", "tool"),
          canonicalNode("chain:plan", "chain"),
          canonicalNode("llm:draft", "llm"),
          canonicalNode("tool:render", "tool"),
          sentinel("__end__", "end"),
        ],
        edges: [
          canonicalEdge("__start__", "agent:root"),
          canonicalEdge("agent:root", "tool:lookup"),
          canonicalEdge("agent:root", "chain:plan"),
          canonicalEdge("chain:plan", "llm:draft"),
          canonicalEdge("llm:draft", "tool:render"),
          canonicalEdge("tool:lookup", "__end__"),
          canonicalEdge("tool:render", "__end__"),
        ],
      },
      "TB",
    );
    const at = rankCoordinates(flow, "TB");

    expect(at["tool:lookup"]).toBe(at["chain:plan"]);
    expect(at["tool:lookup"]).toBeLessThan(at["llm:draft"]);
    expect(at.__end__).toBeGreaterThan(at["tool:render"]);
  });

  it.each(Array.from({ length: 40 }, (_, seed) => seed + 1))(
    "ranks every node of random span tree #%i by its depth",
    (seed) => {
      const { trace, depthByNodeId } = randomTrace(seed);
      const flow = buildFlowData(buildTraceGraph(trace), "TB");
      const at = rankCoordinates(flow, "TB");

      const levelByDepth = new Map();
      Object.entries(depthByNodeId).forEach(([id, depth]) => {
        if (!levelByDepth.has(depth)) levelByDepth.set(depth, at[id]);
        expect({ id, level: at[id] }).toEqual({
          id,
          level: levelByDepth.get(depth),
        });
      });
      const depths = [...levelByDepth.keys()].sort((a, b) => a - b);
      depths.slice(1).forEach((depth, index) => {
        expect(levelByDepth.get(depth)).toBeGreaterThan(
          levelByDepth.get(depths[index]),
        );
      });
    },
  );

  it("keeps siblings on one level when one shares a grouped LLM node with a deeper branch", () => {
    // Verify-r1 M1: every ChatOpenAI call groups into one node. It has a
    // parent on level 1 (intent_classification) and one on level 2
    // (prompt_building), so it must sit on level 3. intent_classification
    // still belongs on level 1 with its siblings, not next to
    // prompt_building.
    const graph = buildTraceGraph([
      traceSpan("agent", "Agent", "agent", 0, 10, [
        traceSpan("ip", "input_processing", "chain", 1, 2),
        traceSpan("ic", "intent_classification", "chain", 1, 3, [
          traceSpan("llm1", "ChatOpenAI", "llm", 1.5, 2.5),
        ]),
        traceSpan("rg", "response_generation", "chain", 1, 9, [
          traceSpan("pb", "prompt_building", "chain", 2, 8, [
            traceSpan("llm2", "ChatOpenAI", "llm", 3, 7),
          ]),
        ]),
      ]),
    ]);
    const flow = buildFlowData(graph, "TB");
    const at = rankCoordinates(flow, "TB");

    expect(at["chain:intent_classification"]).toBe(
      at["chain:input_processing"],
    );
    expect(at["chain:response_generation"]).toBe(at["chain:input_processing"]);
    expect(at["chain:prompt_building"]).toBeGreaterThan(
      at["chain:intent_classification"],
    );
    expect(at["llm:ChatOpenAI"]).toBeGreaterThan(at["chain:prompt_building"]);
    expectRowsFollowLevels(flow, expectedLevels(graph));
  });

  it.each(Array.from({ length: 40 }, (_, seed) => seed + 101))(
    "puts every node of shared-leaf span tree #%i one level past its deepest parent",
    (seed) => {
      const graph = buildTraceGraph(randomSharedLeafTrace(seed));
      expectRowsFollowLevels(buildFlowData(graph, "TB"), expectedLevels(graph));
    },
  );

  it.each(["TB", "LR"])(
    "lays out recorded nodes exactly as if Stop were absent (%s)",
    (direction) => {
      const graph = buildTraceGraph(randomTrace(7).trace);
      const withoutStop = {
        ...graph,
        nodes: graph.nodes.filter((node) => node.type !== "end"),
        edges: graph.edges.filter((edge) => edge.target !== "__end__"),
      };
      const positions = (flow) =>
        Object.fromEntries(
          flow.nodes
            .filter((node) => node.id !== "__end__")
            .map((node) => [node.id, node.position]),
        );

      const flow = buildFlowData(graph, direction);
      expect(positions(flow)).toEqual(
        positions(buildFlowData(withoutStop, direction)),
      );

      const at = rankCoordinates(flow, direction);
      const deepest = Math.max(
        ...flow.nodes
          .filter((node) => node.id !== "__end__")
          .map((node) => at[node.id]),
      );
      expect(at.__end__).toBeGreaterThan(deepest);
      flow.nodes.forEach((node) => {
        expect(Number.isFinite(node.position.x)).toBe(true);
        expect(Number.isFinite(node.position.y)).toBe(true);
      });
    },
  );
});

describe("buildFlowData places Stop on dagre's rank axis", () => {
  // dagre reads rankdir case-insensitively and reverses the rank axis for
  // BT/RL. Stop must follow the same reading or it lands beside the graph.
  const extent = (flow, axis) => {
    const values = flow.nodes
      .filter((node) => node.id !== "__end__")
      .map((node) => node.position[axis]);
    return { min: Math.min(...values), max: Math.max(...values) };
  };

  it.each([
    ["TB", "y", "after"],
    ["tb", "y", "after"],
    ["BT", "y", "before"],
    ["LR", "x", "after"],
    ["lr", "x", "after"],
    ["RL", "x", "before"],
  ])("%s puts Stop past the last level along %s", (direction, axis, side) => {
    const flow = buildFlowData(buildTraceGraph(screenshotTrace()), direction);
    const stop = flow.nodes.find((node) => node.id === "__end__").position;
    const { min, max } = extent(flow, axis);

    if (side === "after") expect(stop[axis]).toBeGreaterThan(max);
    else expect(stop[axis]).toBeLessThan(min);

    const cross = axis === "y" ? "x" : "y";
    const span = extent(flow, cross);
    expect(stop[cross]).toBeGreaterThanOrEqual(span.min);
    expect(stop[cross]).toBeLessThanOrEqual(span.max);
  });
});

// ---------------------------------------------------------------------------
// #1379: dagre gives box centers, and nodes render 80-144 px wide depending
// on the label, so no fixed size turns a center into every node's top-left
// corner. buildFlowData returns the centers and React Flow centers each node
// on its position. Siblings in the trace detail (TB) need room for labels.
// ---------------------------------------------------------------------------

describe("AgentGraph centers every node on its dagre position (#1379)", () => {
  // The layout boxes layoutGraph gives dagre, by node type.
  const layoutBox = (node) =>
    node.data.type === "start" || node.data.type === "end"
      ? { x: SENTINEL_WIDTH, y: SENTINEL_HEIGHT }
      : { x: AGENT_NODE_WIDTH, y: AGENT_NODE_HEIGHT };
  const sentinel = (id, type) =>
    canonicalNode(id, type, {
      span_count: 0,
      avg_latency_ms: 0,
      total_tokens: 0,
      total_cost: 0,
    });
  const linearGraph = () => ({
    nodes: [
      sentinel("__start__", "start"),
      canonicalNode("agent:root"),
      sentinel("__end__", "end"),
    ],
    edges: [
      canonicalEdge("__start__", "agent:root"),
      canonicalEdge("agent:root", "__end__"),
    ],
    path_edges: [],
  });
  const byId = (nodes) =>
    Object.fromEntries(nodes.map((node) => [node.id, node]));

  // Sizes nodes render at in the browser, which differ from the layout boxes:
  // the Start/Stop pills are about 44-59 x 20 px; a regular node is 80 px
  // wide with a short label, 144 px with a long one, and about 38 px tall.
  const RENDERED = {
    x: { start: 44, end: 59, root: [80, 144] },
    y: { start: 20, end: 20, root: [38, 44] },
  };

  // Where React Flow draws a node's center along one axis: it puts the
  // node's origin point (React Flow's default is the top-left) on position.
  const drawnCenter = (node, origin, axis, size) =>
    node.position[axis] - origin[axis === "x" ? 0 : 1] * size + size / 2;

  it.each([
    ["TB", "x"],
    ["LR", "y"],
  ])(
    "draws Start and Stop centered on the flow axis at any rendered node size (%s)",
    (direction, cross) => {
      reactFlowProps.last = null;
      render(
        <AgentGraph
          data={linearGraph()}
          direction={direction}
          isLoading={false}
          isError={false}
        />,
      );
      const { nodes, nodeOrigin = [0, 0] } = reactFlowProps.last;
      const at = byId(nodes);
      const sizes = RENDERED[cross];

      sizes.root.forEach((rootSize) => {
        const axis = drawnCenter(at["agent:root"], nodeOrigin, cross, rootSize);
        const start = drawnCenter(at.__start__, nodeOrigin, cross, sizes.start);
        const stop = drawnCenter(at.__end__, nodeOrigin, cross, sizes.end);
        expect(Math.abs(start - axis)).toBeLessThanOrEqual(0.5);
        expect(Math.abs(stop - axis)).toBeLessThanOrEqual(0.5);
      });
    },
  );

  it.each([
    ["TB", "x"],
    ["LR", "y"],
  ])(
    "returns dagre centers: Start, root and Stop share one cross coordinate (%s)",
    (direction, cross) => {
      const flow = buildFlowData(linearGraph(), direction);
      const at = byId(flow.nodes);

      flow.nodes.forEach((node) => {
        expect(Number.isFinite(node.position.x)).toBe(true);
        expect(Number.isFinite(node.position.y)).toBe(true);
      });
      expect(at.__start__.position[cross]).toBeCloseTo(
        at["agent:root"].position[cross],
      );
      expect(at.__end__.position[cross]).toBeCloseTo(
        at["agent:root"].position[cross],
      );
      // Comparing positions with each other holds under any shift of the
      // whole drawing, so it also passed on the old top-left placement, which
      // moved every node back by half an AgentNode. This pins centres: the
      // root's box is the widest across the flow (AGENT_NODE_WIDTH 140 over
      // SENTINEL_WIDTH 50 in TB, AGENT_NODE_HEIGHT 44 over SENTINEL_HEIGHT 32
      // in LR, agentGraphLayout.ts:6-9), and dagre's translateGraph puts the
      // drawing's nearest box edge at the margin, 0 here (layoutGraph sets no
      // marginx or marginy, AgentGraph.jsx:721-726). So the root's centre is
      // half its box from 0: 70 px in TB, 22 px in LR, where the old
      // placement gives 0. This rests on dagre's own behaviour, not on code in
      // this repo; CI is the proof.
      expect(at["agent:root"].position[cross]).toBeCloseTo(
        layoutBox(at["agent:root"])[cross] / 2,
      );
    },
  );

  it.each([
    ["TB", "y"],
    ["LR", "x"],
  ])(
    "keeps a full rank gap on the edges into and out of the sentinels (%s)",
    (direction, main) => {
      const at = byId(buildFlowData(linearGraph(), direction).nodes);
      const near = (node) => node.position[main] - layoutBox(node)[main] / 2;
      const far = (node) => node.position[main] + layoutBox(node)[main] / 2;
      const ranksep = layoutRanksep(direction);

      expect(near(at["agent:root"]) - far(at.__start__)).toBeCloseTo(ranksep);
      expect(near(at.__end__) - far(at["agent:root"])).toBeCloseTo(ranksep);
    },
  );

  it("leaves at least 60 px between sibling nodes in the trace detail layout (TB)", () => {
    const siblings = ["tool:lookup", "chain:plan", "llm:draft"];
    const flow = buildFlowData(
      {
        nodes: [
          canonicalNode("agent:root"),
          canonicalNode("tool:lookup", "tool"),
          canonicalNode("chain:plan", "chain"),
          canonicalNode("llm:draft", "llm"),
        ],
        edges: siblings.map((id) => canonicalEdge("agent:root", id)),
      },
      "TB",
    );
    const row = flow.nodes.filter((node) => siblings.includes(node.id));

    expect(new Set(row.map((node) => node.position.y)).size).toBe(1);
    const centers = row.map((node) => node.position.x).sort((a, b) => a - b);
    centers.slice(1).forEach((center, index) => {
      const gap = center - centers[index] - AGENT_NODE_WIDTH;
      expect(gap).toBeGreaterThanOrEqual(60);
    });
  });
});

describe("AgentGraph request states", () => {
  it("renders loading before validating absent pending data", () => {
    render(<AgentGraph data={undefined} isLoading isError={false} />);

    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.getByText("Loading graph data…")).toBeInTheDocument();
  });

  it("gives the server's reason where asking again would not help", () => {
    render(<AgentGraph isLoading={false} isError refusal="Too many calls." />);

    expect(screen.getByText("Too many calls.")).toBeInTheDocument();
    expect(screen.queryByText(/Please retry/)).not.toBeInTheDocument();
  });

  it("renders a sanitized error before validating absent failed data", () => {
    render(<AgentGraph data={undefined} isLoading={false} isError />);

    expect(
      screen.getByText(
        "We couldn't load the agent graph. Please retry in a moment.",
      ),
    ).toBeInTheDocument();
  });

  it("renders a neutral paused state when the exact job outlives polling", () => {
    render(
      <AgentGraph
        data={undefined}
        isLoading={false}
        isError={false}
        pollingPaused
      />,
    );

    expect(screen.getByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeVisible();
    expect(
      screen.queryByText(
        "We couldn't load the agent graph. Please retry in a moment.",
      ),
    ).not.toBeInTheDocument();
  });

  it("keeps a cached graph visible while reporting paused polling", () => {
    const { container } = render(
      <AgentGraph
        data={{
          nodes: [canonicalNode("agent:a")],
          edges: [],
          path_edges: [],
        }}
        isLoading={false}
        isError={false}
        pollingPaused
      />,
    );

    expect(screen.getByText(AGGREGATION_POLLING_PAUSED_MESSAGE)).toBeVisible();
    expect(container.querySelector(".react-flow")).toBeInTheDocument();
  });
});


it("preserves numeric Agent Graph metrics and labels incomplete node/edge coverage", () => {
  const cost_coverage = { status: "partial", known_subtotal: 1.25, known_fact_count: 1, unknown_fact_count: 1 };
  const graph = buildFlowData({
    nodes: [canonicalNode("agent:parent"), canonicalNode("llm:chat", "llm", { total_cost: 1.25, cost_coverage })],
    edges: [canonicalEdge("agent:parent", "llm:chat", { total_cost: 1.25, cost_coverage })],
  });
  expect(dataById(graph, "llm:chat").total_cost).toBe(1.25);
  expect(dataById(graph, "llm:chat").cost_coverage).toEqual(cost_coverage);
  expect(graph.edges[0].label).toContain("Partial · Known subtotal $1.25");
});

it("does not turn all-unknown edge amounts into free prices", () => {
  const graph = buildFlowData({
    nodes: [canonicalNode("agent:parent"), canonicalNode("llm:chat", "llm")],
    edges: [canonicalEdge("agent:parent", "llm:chat", { total_cost: 0, cost_coverage: {
      status: "unknown", known_subtotal: 0, known_fact_count: 0, unknown_fact_count: 1,
    } })],
  });
  expect(graph.edges[0].label).toContain("Unknown");
  expect(graph.edges[0].label).not.toContain("$0");
});

// ---------------------------------------------------------------------------
// TH-11549: "As it ran" observed-order layer. buildFlowData's 4th argument
// adds observed sibling-order edges on top of a dimmed topology. React Flow
// does not draw edges in jsdom (setupTests stubs ResizeObserver), so these
// tests assert on buildFlowData output and only check that the render mounts.
// They do NOT cover the DOM testids (observed-order-edge and its data-*
// attributes, observed-order-edge-label), the "×N" label or the self-loop arc
// geometry: those belong to ObservedOrderEdge / observedOrderEdgePath and need
// their own component test. Here we pin only the edge type and the data that
// drive them.
// ---------------------------------------------------------------------------

const observedEdge = (source, target, transition_count = 1) => ({
  source,
  target,
  transition_count,
  trace_count: 1,
  is_self_loop: source === target,
  ordering_basis: "observed_start_order",
});

const isObserved = (edge) => edge.id.startsWith("oe-");

const expectNoOpacityKeys = (edge) => {
  expect(edge).not.toHaveProperty("style.opacity");
  expect(edge).not.toHaveProperty("labelStyle.opacity");
  expect(edge).not.toHaveProperty("labelBgStyle.opacity");
};

// One labelled edge (×2), one unlabelled edge and one synthetic skipped edge.
const dimmingGraph = () => ({
  nodes: [
    canonicalNode("agent:a"),
    canonicalNode("tool:b", "tool"),
    canonicalNode("llm:c", "llm"),
  ],
  edges: [
    canonicalEdge("agent:a", "tool:b", { transition_count: 2 }),
    canonicalEdge("agent:a", "llm:c"),
    canonicalEdge("tool:b", "llm:c", { _skipped: true }),
  ],
});

const twoNodeGraph = () => ({
  nodes: [canonicalNode("agent:a"), canonicalNode("tool:b", "tool")],
  edges: [canonicalEdge("agent:a", "tool:b")],
});

// Sequential siblings under one root: plan, search, plan, search.
const sequentialTrace = () => [
  traceSpan("root", "Root", "agent", 0, 10, [
    traceSpan("p1", "plan", "chain", 1, 2),
    traceSpan("s1", "search", "tool", 2, 3),
    traceSpan("p2", "plan", "chain", 3, 4),
    traceSpan("s2", "search", "tool", 4, 5),
  ]),
];

describe("buildFlowData observed-order layer (TH-11549)", () => {
  describe("default (Structure) output is unchanged", () => {
    it("pins an unlabelled topology edge exactly, with no opacity keys", () => {
      const theme = createTheme();
      const expectedEdge = {
        id: "e-0",
        source: "agent:a",
        target: "tool:b",
        type: "default",
        animated: false,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          color: theme.palette.text.disabled,
          width: 8,
          height: 8,
        },
        style: { stroke: theme.palette.divider, strokeWidth: 2 },
      };

      expect(buildFlowData(twoNodeGraph(), "TB", theme).edges).toStrictEqual([
        expectedEdge,
      ]);
      expect(
        buildFlowData(twoNodeGraph(), "TB", theme, undefined).edges,
      ).toStrictEqual([expectedEdge]);
    });

    it.each(["TB", "LR"])(
      "treats an omitted 4th argument as Structure for a trace graph (%s)",
      (direction) => {
        const graph = buildTraceGraph(screenshotTrace());
        const flow = buildFlowData(graph, direction);

        expect(flow).toStrictEqual(
          buildFlowData(graph, direction, null, undefined),
        );
        expect(flow.edges.length).toBeGreaterThan(0);
        flow.edges.forEach((edge) => {
          expect(edge.type).toBe("default");
          expect(isObserved(edge)).toBe(false);
          expectNoOpacityKeys(edge);
        });
      },
    );

    it("leaves labelled and skipped edges without opacity keys", () => {
      const flow = buildFlowData(dimmingGraph(), "TB");

      expect(flow.edges.map((edge) => edge.id)).toEqual([
        "e-0",
        "e-1",
        "e-skipped-2",
      ]);
      expect(flow.edges[0].label).toBe("×2");
      flow.edges.forEach(expectNoOpacityKeys);
    });
  });

  describe("observed edges appear only when passed", () => {
    it("appends oe-* edges after every topology edge, in input order", () => {
      const graph = buildTraceGraph(screenshotTrace());
      const base = buildFlowData(graph, "TB");
      const obs = [
        observedEdge("chain:input_processing", "llm:intent_classification", 2),
        observedEdge("unknown:quality_check", "unknown:quality_check"),
      ];
      const flow = buildFlowData(graph, "TB", null, obs);

      expect(flow.edges.map((edge) => edge.id)).toEqual([
        ...base.edges.map((edge) => edge.id),
        "oe-0",
        "oe-1",
      ]);
      expect(flow.edges.filter(isObserved)).toEqual([
        {
          id: "oe-0",
          source: "chain:input_processing",
          target: "llm:intent_classification",
          type: "observedOrder",
          animated: false,
          zIndex: 4,
          markerEnd: {
            type: MarkerType.ArrowClosed,
            color: undefined,
            width: 10,
            height: 10,
          },
          style: { stroke: undefined, strokeWidth: 1.5 },
          data: { transition_count: 2, is_self_loop: false },
        },
        {
          id: "oe-1",
          source: "unknown:quality_check",
          target: "unknown:quality_check",
          type: "observedOrder",
          animated: false,
          zIndex: 4,
          markerEnd: {
            type: MarkerType.ArrowClosed,
            color: undefined,
            width: 10,
            height: 10,
          },
          style: { stroke: undefined, strokeWidth: 1.5 },
          data: { transition_count: 1, is_self_loop: true },
        },
      ]);
      flow.edges.filter(isObserved).forEach((edge) => {
        expect(edge).not.toHaveProperty("label");
        expect(edge).not.toHaveProperty("style.opacity");
      });
    });

    it("keeps every topology edge identical apart from the dim opacity", () => {
      const graph = buildTraceGraph(screenshotTrace());
      const base = buildFlowData(graph, "TB");
      const flow = buildFlowData(graph, "TB", null, [
        observedEdge("chain:input_processing", "chain:response_generation"),
      ]);
      const dim = action.disabledOpacity;

      flow.edges
        .filter((edge) => !isObserved(edge))
        .forEach((edge, index) => {
          const before = base.edges[index];
          expect(edge).toStrictEqual({
            ...before,
            style: { ...before.style, opacity: dim },
            ...(before.labelStyle && {
              labelStyle: { ...before.labelStyle, opacity: dim },
              labelBgStyle: { ...before.labelBgStyle, opacity: dim },
            }),
          });
        });
    });

    it("colours observed edges from theme.palette.text.primary", () => {
      const theme = createTheme();
      const flow = buildFlowData(dimmingGraph(), "LR", theme, [
        observedEdge("agent:a", "llm:c", 2),
      ]);

      expect(flow.edges.filter(isObserved)).toStrictEqual([
        {
          id: "oe-0",
          source: "agent:a",
          target: "llm:c",
          type: "observedOrder",
          animated: false,
          zIndex: 4,
          markerEnd: {
            type: MarkerType.ArrowClosed,
            color: theme.palette.text.primary,
            width: 10,
            height: 10,
          },
          style: { stroke: theme.palette.text.primary, strokeWidth: 1.5 },
          data: { transition_count: 2, is_self_loop: false },
        },
      ]);
    });

    it.each(["TB", "LR"])(
      "does not move any node: dagre never sees observed edges (%s)",
      (direction) => {
        const graph = buildTraceGraph(screenshotTrace());
        // Back edges and cross-level edges would shift ranks if dagre saw them.
        const obs = [
          observedEdge("chain:response_generation", "chain:input_processing"),
          observedEdge("agent:Agent", "llm:generate", 4),
          observedEdge("llm:generate", "agent:Agent"),
          observedEdge("chain:prompt_building", "chain:prompt_building", 2),
        ];

        expect(buildFlowData(graph, direction, null, obs).nodes).toStrictEqual(
          buildFlowData(graph, direction).nodes,
        );
      },
    );

    it("does not let observed counts rescale topology stroke widths", () => {
      const widths = (flow) =>
        flow.edges
          .filter((edge) => !isObserved(edge))
          .map((edge) => edge.style.strokeWidth);

      expect(
        widths(
          buildFlowData(dimmingGraph(), "TB", null, [
            observedEdge("agent:a", "tool:b", 50),
          ]),
        ),
      ).toEqual(widths(buildFlowData(dimmingGraph(), "TB")));
    });

    it("accepts buildObservedOrderEdges output for the same trace", () => {
      const trace = sequentialTrace();
      const obs = buildObservedOrderEdges(trace);
      const flow = buildFlowData(buildTraceGraph(trace), "TB", null, obs);
      const nodeIds = new Set(flow.nodes.map((node) => node.id));
      const observed = flow.edges.filter(isObserved);

      expect(obs.length).toBeGreaterThan(0);
      expect(observed).toHaveLength(obs.length);
      observed.forEach((edge) => {
        expect(nodeIds.has(edge.source)).toBe(true);
        expect(nodeIds.has(edge.target)).toBe(true);
      });
    });
  });

  describe("topology is dimmed in As it ran mode", () => {
    it.each([
      ["no observed edges", []],
      ["observed edges", [observedEdge("tool:b", "llm:c", 2)]],
    ])("dims regular edges and their labels with %s (no theme)", (_, obs) => {
      const flow = buildFlowData(dimmingGraph(), "TB", null, obs);
      const byId = Object.fromEntries(
        flow.edges.map((edge) => [edge.id, edge]),
      );
      const dim = action.disabledOpacity;

      expect(byId["e-0"].style.opacity).toBe(dim);
      expect(byId["e-0"].labelStyle.opacity).toBe(dim);
      expect(byId["e-0"].labelBgStyle.opacity).toBe(dim);
      expect(byId["e-1"].style.opacity).toBe(dim);
      expect(byId["e-1"]).not.toHaveProperty("label");
      expect(byId["e-1"]).not.toHaveProperty("labelStyle");
      // Skipped-path edges keep their own emphasis.
      expectNoOpacityKeys(byId["e-skipped-2"]);
      expect(flow.edges.filter(isObserved)).toHaveLength(obs.length);
      flow.edges.filter(isObserved).forEach(expectNoOpacityKeys);
    });

    it("reads the dim opacity from the theme when one is given", () => {
      const theme = createTheme({
        palette: { action: { disabledOpacity: 0.25 } },
      });
      const dim = theme.palette.action.disabledOpacity;
      expect(dim).not.toBe(action.disabledOpacity);

      const flow = buildFlowData(dimmingGraph(), "TB", theme, []);
      const byId = Object.fromEntries(
        flow.edges.map((edge) => [edge.id, edge]),
      );

      expect(byId["e-0"].style.opacity).toBe(dim);
      expect(byId["e-0"].labelStyle.opacity).toBe(dim);
      expect(byId["e-0"].labelBgStyle.opacity).toBe(dim);
      expect(byId["e-1"].style.opacity).toBe(dim);
      expectNoOpacityKeys(byId["e-skipped-2"]);
    });
  });

  describe("self-loops", () => {
    it("draws an observed self-loop with the observedOrder loop edge type", () => {
      const graph = {
        nodes: [canonicalNode("agent:a"), canonicalNode("tool:b", "tool")],
        edges: [
          canonicalEdge("agent:a", "tool:b"),
          canonicalEdge("agent:a", "agent:a"),
        ],
      };
      const flow = buildFlowData(graph, "TB", null, [
        observedEdge("agent:a", "agent:a", 3),
      ]);
      const loop = flow.edges.find(isObserved);

      expect(loop).toEqual(
        expect.objectContaining({
          id: "oe-0",
          source: "agent:a",
          target: "agent:a",
          type: "observedOrder",
          animated: false,
          data: { transition_count: 3, is_self_loop: true },
        }),
      );
      expect(loop.type).not.toBe("default");
      // The topology self-loop keeps today's animated default bezier.
      expect(flow.edges.find((edge) => edge.id === "e-1")).toEqual(
        expect.objectContaining({
          source: "agent:a",
          target: "agent:a",
          type: "default",
          animated: true,
        }),
      );
    });
  });

  describe("validation", () => {
    it.each([
      ["an object", {}],
      ["a string", "agent:a->tool:b"],
      ["null", null],
    ])("rejects %s instead of an array", (_, obs) => {
      expect(() => buildFlowData(twoNodeGraph(), "TB", null, obs)).toThrow(
        "Agent Graph observed-order edges must be an array",
      );
    });

    it.each([
      ["a zero transition count", { transition_count: 0 }],
      ["a fractional transition count", { transition_count: 1.5 }],
      ["a string transition count", { transition_count: "2" }],
      ["a missing transition count", { transition_count: undefined }],
      ["is_self_loop true on distinct endpoints", { is_self_loop: true }],
      ["is_self_loop false on a self-loop", { target: "tool:b" }],
      ["a non-boolean is_self_loop", { is_self_loop: "false" }],
      ["an empty source", { source: "" }],
      ["a non-string target", { target: 7 }],
    ])("rejects an edge with %s", (_, override) => {
      const obs = [
        observedEdge("agent:a", "tool:b"),
        { ...observedEdge("tool:b", "agent:a"), ...override },
      ];

      expect(() => buildFlowData(twoNodeGraph(), "TB", null, obs)).toThrow(
        "Agent Graph observed-order edge #1 is malformed",
      );
    });

    it.each([
      ["source", observedEdge("tool:missing", "agent:a")],
      ["target", observedEdge("agent:a", "tool:missing")],
    ])("rejects an unknown %s endpoint", (_, edge) => {
      expect(() => buildFlowData(twoNodeGraph(), "TB", null, [edge])).toThrow(
        `Agent Graph observed-order edge references an unknown node: ${edge.source}->${edge.target}`,
      );
    });
  });
});

describe("AgentGraph As it ran rendering (TH-11549)", () => {
  it.each([
    [
      "observed edges and a self-loop",
      { ...twoNodeGraph(), path_edges: [] },
      [
        observedEdge("agent:a", "tool:b", 2),
        observedEdge("tool:b", "tool:b", 3),
      ],
    ],
    ["an empty observed list", { ...twoNodeGraph(), path_edges: [] }, []],
    [
      "a trace graph",
      buildTraceGraph(sequentialTrace()),
      [
        observedEdge("chain:plan", "tool:search", 2),
        observedEdge("tool:search", "chain:plan"),
      ],
    ],
  ])("mounts React Flow with %s", (_, data, obs) => {
    const { container } = render(
      <AgentGraph
        data={data}
        observedOrderEdges={obs}
        isLoading={false}
        isError={false}
      />,
    );

    expect(container.querySelector(".react-flow")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Collapsed graphs: the producer caps visible nodes and folds the rest into
// one "Other nodes" node carrying member_count.
// ---------------------------------------------------------------------------

const foldedNode = (memberCount = 37) =>
  canonicalNode("aggregate:other", "aggregate", {
    name: "Other nodes",
    trace_count: null,
    trace_count_exact: false,
    is_aggregate: true,
    member_count: memberCount,
  });

const collapsedGraph = (overrides = {}) => ({
  nodes: [canonicalNode("agent:a"), foldedNode()],
  edges: [
    canonicalEdge("agent:a", "aggregate:other", {
      trace_count: null,
      trace_count_exact: false,
      is_aggregate: true,
    }),
  ],
  path_edges: [],
  graph_collapsed: true,
  graph_node_limit: 64,
  omitted_node_count: 37,
  ...overrides,
});

const COLLAPSED_NOTICE =
  'This graph is incomplete. It is limited to 64 nodes, including "Other nodes", which groups 37 more nodes.';

describe("AgentGraph collapsed graph notice", () => {
  it("shows the node limit and the folded node count when collapsed", () => {
    render(
      <AgentGraph data={collapsedGraph()} isLoading={false} isError={false} />,
    );

    expect(screen.getByRole("note")).toHaveTextContent(COLLAPSED_NOTICE);
  });

  it.each([
    ["the graph is not collapsed", { graph_collapsed: false }],
    [
      "the collapse keys are missing",
      {
        graph_collapsed: undefined,
        graph_node_limit: undefined,
        omitted_node_count: undefined,
      },
    ],
  ])("shows no notice when %s", (_, overrides) => {
    const { container } = render(
      <AgentGraph
        data={collapsedGraph(overrides)}
        isLoading={false}
        isError={false}
      />,
    );

    expect(container.querySelector(".react-flow")).toBeInTheDocument();
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it("shows no notice for a graph without any collapse keys", () => {
    render(
      <AgentGraph
        data={{ ...twoNodeGraph(), path_edges: [] }}
        isLoading={false}
        isError={false}
      />,
    );

    expect(screen.queryByRole("note")).not.toBeInTheDocument();
  });

  it("builds the notice text from the limit and the folded count", () => {
    const singular = collapsedGraph({ omitted_node_count: 1 });

    expect(collapsedGraphNotice(collapsedGraph())).toBe(COLLAPSED_NOTICE);
    expect(collapsedGraphNotice(singular)).toBe(
      'This graph is incomplete. It is limited to 64 nodes, including "Other nodes", which groups 1 more node.',
    );
  });

  it.each([
    ["graph_collapsed is false", { graph_collapsed: false }],
    ["graph_collapsed is missing", { graph_collapsed: undefined }],
  ])("returns no notice text when %s", (_, overrides) => {
    expect(collapsedGraphNotice(collapsedGraph(overrides))).toBeNull();
  });

  it.each([
    ["the limit is missing", { graph_node_limit: undefined }],
    ["the folded count is missing", { omitted_node_count: undefined }],
    ["the folded count is zero", { omitted_node_count: 0 }],
  ])("reports a collapsed graph as incomplete when %s", (_, overrides) => {
    expect(collapsedGraphNotice(collapsedGraph(overrides))).toBe(
      'This graph is incomplete. Some nodes are grouped into "Other nodes".',
    );
  });
});

describe("AgentGraph folded node member count", () => {
  it("shows the member count next to the folded node name", () => {
    render(<AgentNode data={foldedNode(37)} />);

    const nameRow = screen.getByText("Other nodes").parentElement;
    expect(
      within(nameRow).getByText("37 nodes grouped here"),
    ).toBeInTheDocument();
    expect(within(nameRow).getByText("37")).toHaveAttribute(
      "aria-hidden",
      "true",
    );
  });

  it("shows no member count on an ordinary node", () => {
    render(<AgentNode data={canonicalNode("agent:a")} />);

    expect(screen.getByText("a")).toBeInTheDocument();
    expect(screen.queryByText(/grouped here/)).not.toBeInTheDocument();
  });

  it("keeps member_count and is_aggregate on the folded node data", () => {
    const graph = buildFlowData(collapsedGraph());

    expect(dataById(graph, "aggregate:other")).toEqual(
      expect.objectContaining({ is_aggregate: true, member_count: 37 }),
    );
    expect(dataById(graph, "agent:a")).not.toHaveProperty("member_count");
    expect(dataById(graph, "agent:a")).not.toHaveProperty("is_aggregate");
  });

  it("describes the count for screen readers", () => {
    render(<AggregateMemberCount data={foldedNode(37)} />);

    expect(screen.getByText("37 nodes grouped here")).toBeInTheDocument();
    expect(screen.getByText("37")).toHaveAttribute("aria-hidden", "true");
  });

  it("uses the singular for a folded node with one member", () => {
    render(<AggregateMemberCount data={foldedNode(1)} />);

    expect(screen.getByText("1 node grouped here")).toBeInTheDocument();
  });

  it.each([
    ["an ordinary node", canonicalNode("agent:a")],
    [
      "a folded node without member_count",
      { ...foldedNode(), member_count: undefined },
    ],
  ])("renders no member count for %s", (_, data) => {
    const { container } = render(<AggregateMemberCount data={data} />);

    expect(container).toBeEmptyDOMElement();
  });
});

describe("AgentGraph aggregate node non-filterability", () => {
  it("uses default cursor on folded aggregate and sentinel nodes and pointer on ordinary nodes", () => {
    const { unmount } = render(<AgentNode data={foldedNode(37)} />);
    const aggregateBox =
      screen.getByText("Other nodes").parentElement.parentElement.parentElement;
    expect(getComputedStyle(aggregateBox).cursor).toBe("default");
    unmount();

    const { unmount: unmountSentinel } = render(
      <AgentNode data={canonicalNode("__start__", "start", { name: "Start" })} />,
    );
    const sentinelBox =
      screen.getByText("Start").parentElement.parentElement.parentElement;
    expect(getComputedStyle(sentinelBox).cursor).toBe("default");
    unmountSentinel();

    render(<AgentNode data={canonicalNode("agent:a")} />);
    const normalBox =
      screen.getByText("a").parentElement.parentElement.parentElement;
    expect(getComputedStyle(normalBox).cursor).toBe("pointer");
  });

  it("ignores clicks on aggregate and sentinel nodes while forwarding normal nodes", () => {
    const onNodeClick = vi.fn();
    render(
      <AgentGraph
        data={collapsedGraph()}
        isLoading={false}
        isError={false}
        onNodeClick={onNodeClick}
      />,
    );

    const flowNodes = reactFlowProps.last.nodes;
    const aggregateFlowNode = flowNodes.find(
      (node) => node.id === "aggregate:other",
    );
    const normalFlowNode = flowNodes.find((node) => node.id === "agent:a");

    reactFlowProps.last.onNodeClick({}, aggregateFlowNode);
    reactFlowProps.last.onNodeClick(
      {},
      { data: { id: "aggregate:type-only", type: "aggregate" } },
    );
    reactFlowProps.last.onNodeClick({}, { data: { id: "__start__", type: "start" } });
    expect(onNodeClick).not.toHaveBeenCalled();

    reactFlowProps.last.onNodeClick({}, normalFlowNode);
    expect(onNodeClick).toHaveBeenCalledTimes(1);
    expect(onNodeClick).toHaveBeenCalledWith(normalFlowNode.data);
  });
});
