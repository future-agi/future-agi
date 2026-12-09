import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { TraceAgentGraph } from "src/components/traceDetail/TraceLeftPanel";
import {
  buildObservedOrderEdges,
  buildTraceGraph,
} from "src/components/traceDetail/buildTraceGraph";
import AgentGraph, { buildFlowData } from "../AgentGraph";
import {
  AGENT_NODE_HEIGHT,
  AGENT_NODE_WIDTH,
  NODE_ORIGIN,
} from "../agentGraphLayout";
import { observedOrderEdgeCurve } from "../observedOrderEdgePath";
import {
  observedOrderHandles,
  placeObservedOrderLabels,
  topologyLabelRects,
} from "../observedOrderLabelLayout";

// The "×N" chip placement through the production path: the trace panel's
// "As it ran" view renders AgentGraph, which places the chips and hands the
// edges to React Flow. React Flow draws nothing in jsdom, so it is replaced
// by a stub that records its props, and Handle by nothing. Whether React
// Flow has measured the nodes, and the handle boxes it measured, are set per
// test; sizes reach the nodes state the way React Flow reports them, as
// "dimensions" changes through onNodesChange.

const mocks = vi.hoisted(() => ({
  reactFlowProps: vi.fn(),
  nodesInitialized: false,
  handleBounds: new Map(),
}));

vi.mock("@xyflow/react", async (importOriginal) => {
  const actual = await importOriginal();
  const getInternalNode = (id) => {
    const handleBounds = mocks.handleBounds.get(id);
    return handleBounds ? { id, internals: { handleBounds } } : undefined;
  };
  const flowApi = {
    getInternalNode,
    zoomIn: () => {},
    zoomOut: () => {},
    fitView: () => {},
  };
  return {
    ...actual,
    Handle: () => null,
    ReactFlow: (props) => {
      mocks.reactFlowProps(props);
      return <div className="react-flow" />;
    },
    useNodesInitialized: () => mocks.nodesInitialized,
    useReactFlow: () => flowApi,
  };
});

const span = (id, name, type, startS, endS, children = []) => ({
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

// The node ids buildTraceGraph gives the fixture's spans.
const ROOT = "agent:research_orchestrator";
const SEARCH = "tool:search";
const ANSWER = "llm:compose_final_answer";
const FETCH = "tool:fetch";

// The root runs `searches` searches one after another, then answer, fetch
// and answer again. The first search and the fetch each hold an answer too,
// so the answer node has three recorded parents: the root, search and fetch.
// In "As it ran" search repeats itself `searches - 1` times, the only
// labelled observed edge, so its self-loop is oe-0 and the only chip.
const traceWith = (searches) => {
  const done = 4 * searches;
  const searchSpans = Array.from({ length: searches }, (_, i) =>
    span(
      `s${i + 1}`,
      "search",
      "tool",
      4 * i + 1,
      4 * i + 4,
      i === 0 ? [span("a0", "compose_final_answer", "llm", 2, 3)] : [],
    ),
  );
  return [
    span("root", "research_orchestrator", "agent", 0, done + 16, [
      ...searchSpans,
      span("a1", "compose_final_answer", "llm", done + 1, done + 4),
      span("f1", "fetch", "tool", done + 5, done + 8, [
        span("a2", "compose_final_answer", "llm", done + 6, done + 7),
      ]),
      span("a3", "compose_final_answer", "llm", done + 9, done + 12),
    ]),
  ];
};

// search -> search seen 10 times: a "×10" chip.
const TRACE = traceWith(11);
// One more search: the same nodes and edges, laid out in the same places,
// with other counts. search -> search is now seen 11 times.
const TRACE_MORE_SEARCHES = traceWith(12);

// The fixture, worked out by hand (TB).
//
// Layout. AgentGraph lays out root, search, fetch and answer as 140 x 44
// boxes and Start as 50 x 32, nodesep 60, ranksep 50, Stop left out. Its
// ranker puts Start on rank 0, root on 2, search and fetch on 4 and answer
// on 6, one past its deepest parent, so root -> answer crosses ranks 3 to 5
// as zero-width dummies, ordered search's chain, the dummies, fetch's chain.
// Neighbours on a rank are 200 apart for two nodes (70 + 30 + 30 + 70), 110
// for a node and a dummy (70 + 30 + 10) and 20 for two dummies. In each of
// dagre's four Brandes-Köpf passes, once aligned, search sits at 0 and
// fetch at 220. Root and answer join search's chain, the dummies (at 110)
// or fetch's chain depending on the pass: root at 0, 220, 110, 110 and
// answer at 110, 110, 0, 220 (up-left, up-right, down-left, down-right).
// dagre takes the mean of the middle two, 110 for both. Moved so the
// leftmost box starts at 0 (+70), and with rows 50 apart:
const LAID_OUT = {
  __start__: { x: 180, y: 16 },
  [ROOT]: { x: 180, y: 104 },
  [SEARCH]: { x: 70, y: 198 },
  [ANSWER]: { x: 180, y: 292 },
  [FETCH]: { x: 290, y: 198 },
  // One ranksep past answer's box, 314 + 50 + 16, midway across (0 + 360) / 2.
  __end__: { x: 180, y: 380 },
};

// Topology labels: 12px text on 3 x 2 px padding, 8 px a character and a
// 16 px line. root -> search "×11" (30 x 20) sits midway between root's
// bottom (180, 126) and search's top (70, 176), at (125, 151); root ->
// answer "×2" (22 x 20) midway down that straight edge, (126 + 270) / 2 =
// 198, on search's row. Handles sit on the box centres in x, and every
// regular node is drawn 38 px tall, so the drawn labels sit there too.
const LABELS = [
  { left: 110, right: 140, top: 141, bottom: 161 },
  { left: 169, right: 191, top: 188, bottom: 208 },
];

// search's chip. The loop leaves the bottom handle and comes back into the
// top one with its control points 120 px out to the right, so at t = 1/2 it
// is (3 + 3) / 8 x 120 = 90 px right of search's centre and level with it,
// whatever the node's height: (160, 198). The "×10" chip is 10 + 3 x 8 = 34
// x 20, x 143..177, y 188..208, and covers the "×2" label (x from 169) by
// 8 px, so it moves, measured or not. Pushed 10 px down or up it still
// covers 8 x 10 px of the label, pushed 17 px right 22 px across. The next
// spot is 17 px left, x 126..160, 9 px clear of the label:
//  - before measurement it covers search's 140 px layout box (x to 140) by
//    14 px, so the chip goes further along its loop. A clear spot exists
//    there: at t = 1/8 the loop is at (109.4, 227.0), and the chip 10 px
//    below that point, y 227..247, clears search's box (to 220) and
//    answer's (from 270);
//  - measured, search is drawn 90 px wide (x 25..115) and the spot is 11 px
//    clear of it, so the chip goes there.
// With the positions read as the top-left corners of the drawn boxes (the
// boundary bug this guards against), each box and its handles would be
// taken half its size right of and below where React Flow draws it:
// search's loop 45 px right, root's and answer's 144 px boxes and so the
// "×2" label 72 px right. The chip's default spot (x 188..222) would then
// end 19 px short of the label (x 241..263) and no chip would move.
const MEASURED_PLACEMENTS = { "oe-0": { t: 0.5, dx: -17, dy: 0 } };

// The flow AgentGraph builds for a trace in "As it ran", before placement.
const asItRanFlow = (trace = TRACE, direction = "TB") =>
  buildFlowData(
    buildTraceGraph(trace),
    direction,
    null,
    buildObservedOrderEdges(trace),
  );

// The flow as the label pass reads it before measurement: each position the
// top-left corner of the node's layout box, which is centred on the node.
const layoutBoxFlow = (flow) => ({
  nodes: flow.nodes.map(({ id, position }) => ({
    id,
    position: {
      x: position.x - AGENT_NODE_WIDTH / 2,
      y: position.y - AGENT_NODE_HEIGHT / 2,
    },
  })),
  edges: flow.edges,
});

const latestFlowProps = () => {
  const props = mocks.reactFlowProps.mock.calls.at(-1)?.[0];
  if (!props) throw new Error("React Flow was never rendered");
  return props;
};

// The label placements on the edges React Flow was last given, by edge id.
const placementsOf = (edges) =>
  Object.fromEntries(
    edges
      .filter((edge) => edge.data?.label_placement)
      .map((edge) => [edge.id, edge.data.label_placement]),
  );

// The observed self-loops among those edges, with their counts, so a
// placement map is never read off an edge list that lost the chips.
const selfLoopsOf = (edges) =>
  edges
    .filter(
      (edge) => edge.type === "observedOrder" && edge.source === edge.target,
    )
    .map((edge) => [edge.source, edge.data?.transition_count]);

// Each node's id and laid-out position, in node order.
const positionsOf = (nodes) => nodes.map(({ id, position }) => [id, position]);

// TRACE's one self-loop: search -> search, seen 10 times.
const TRACE_SELF_LOOPS = [[SEARCH, 10]];

const showAsItRan = () => {
  render(<TraceAgentGraph spans={TRACE} onSelectSpan={vi.fn()} />);
  fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));
};

// Drawn sizes, as React Flow would measure them: Start and Stop as small
// pills, the short-named search and fetch 90 px wide, the long-named root
// and answer 144 px (AgentNode draws 80-144 px), every regular node 38 px
// tall.
const sizeOf = (node) => {
  if (node.data?.type === "start" || node.data?.type === "end") {
    return { width: 44, height: 20 };
  }
  return node.id === ROOT || node.id === ANSWER
    ? { width: 144, height: 38 }
    : { width: 90, height: 38 };
};

// AgentNode's handles in TB: 1 px boxes on the middle of the bottom side
// (source) and of the top side (target), relative to the box's top-left
// corner, as React Flow measures them.
const handleBoxes = ({ width, height }) => ({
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

// The same nodes as the placement pass should see them: React Flow centres
// each drawn box on the node's position (nodeOrigin [0.5, 0.5]), and the
// ends of an edge sit half a pixel past the middle of the bottom and top
// sides, on the far side of those handles.
const drawnGeometry = (flow) =>
  new Map(
    flow.nodes.map((node) => {
      const { x, y } = node.position;
      const { width, height } = sizeOf(node);
      return [
        node.id,
        {
          rect: {
            left: x - width / 2,
            right: x + width / 2,
            top: y - height / 2,
            bottom: y + height / 2,
          },
          source: { x, y: y + height / 2 + 0.5 },
          target: { x, y: y - height / 2 - 0.5 },
        },
      ];
    }),
  );

// React Flow reporting the drawn size and handle boxes of every node.
const measureNodes = (flow) => {
  flow.nodes.forEach((node) => {
    mocks.handleBounds.set(node.id, handleBoxes(sizeOf(node)));
  });
  act(() => {
    latestFlowProps().onNodesChange(
      flow.nodes.map((node) => ({
        id: node.id,
        type: "dimensions",
        dimensions: sizeOf(node),
      })),
    );
  });
};

describe("AgentGraph chip placement through the trace panel", () => {
  beforeEach(() => {
    mocks.reactFlowProps.mockClear();
    mocks.nodesInitialized = false;
    mocks.handleBounds.clear();
  });

  it("lays the fixture out as worked out above", () => {
    const flow = asItRanFlow();

    expect(Object.fromEntries(positionsOf(flow.nodes))).toEqual(LAID_OUT);
    expect(selfLoopsOf(flow.edges)).toEqual(TRACE_SELF_LOOPS);
    const layout = layoutBoxFlow(flow);
    expect(topologyLabelRects(layout, "TB")).toEqual(LABELS);
    expect(topologyLabelRects(layout, "TB", drawnGeometry(flow))).toEqual(
      LABELS,
    );
    const corner = layout.nodes.find(({ id }) => id === SEARCH).position;
    const loop = observedOrderEdgeCurve(
      observedOrderHandles("TB", corner, corner, true),
    );
    expect([loop.labelX, loop.labelY]).toEqual([160, 198]);
  });

  it("hands React Flow no observed edges in the Structure view", () => {
    render(<TraceAgentGraph spans={TRACE} onSelectSpan={vi.fn()} />);

    const { edges } = latestFlowProps();
    expect(edges.length).toBeGreaterThan(0);
    expect(edges.some((edge) => edge.type === "observedOrder")).toBe(false);
  });

  it("places the chips from the layout boxes before React Flow has measured the nodes", () => {
    showAsItRan();
    const props = latestFlowProps();
    // drawnGeometry and layoutBoxFlow read positions as centres.
    expect(props.nodeOrigin).toBe(NODE_ORIGIN);
    expect(NODE_ORIGIN).toEqual([0.5, 0.5]);

    const expected = placeObservedOrderLabels(
      layoutBoxFlow(asItRanFlow()),
      "TB",
    );
    // search's chip covers the "×2" label and moves; 17 px left would cover
    // search's 140 px layout box, so it moves somewhere else.
    expect(Object.keys(expected)).toEqual(["oe-0"]);
    expect(expected["oe-0"]).not.toEqual(MEASURED_PLACEMENTS["oe-0"]);
    expect(selfLoopsOf(props.edges)).toEqual(TRACE_SELF_LOOPS);
    expect(placementsOf(props.edges)).toEqual(expected);
  });

  it("places the chips again from the measured boxes and handles", () => {
    mocks.nodesInitialized = true;
    showAsItRan();
    const flow = asItRanFlow();
    const modelPlacements = placeObservedOrderLabels(layoutBoxFlow(flow), "TB");

    // Until the nodes state holds sizes, the layout boxes are used.
    expect(Object.keys(modelPlacements)).toEqual(["oe-0"]);
    expect(selfLoopsOf(latestFlowProps().edges)).toEqual(TRACE_SELF_LOOPS);
    expect(placementsOf(latestFlowProps().edges)).toEqual(modelPlacements);

    measureNodes(flow);

    const { edges } = latestFlowProps();
    // The same labelled loop is still drawn after the sizes arrive.
    expect(selfLoopsOf(edges)).toEqual(TRACE_SELF_LOOPS);
    // Drawn 90 px wide, search leaves room for the chip 17 px left of its
    // default spot (x 126..160): 11 px clear of search, 9 px of the label.
    expect(placementsOf(edges)).toEqual(MEASURED_PLACEMENTS);
    expect(
      placeObservedOrderLabels(layoutBoxFlow(flow), "TB", drawnGeometry(flow)),
    ).toEqual(MEASURED_PLACEMENTS);
    expect(modelPlacements["oe-0"]).not.toEqual(MEASURED_PLACEMENTS["oe-0"]);
  });

  it("keeps the measured nodes when switching to As it ran, so the chips are placed only from the drawn boxes", () => {
    mocks.nodesInitialized = true;
    render(<TraceAgentGraph spans={TRACE} onSelectSpan={vi.fn()} />);
    const flow = asItRanFlow();
    // Structure and As it ran lay out the same nodes; measure them in
    // Structure.
    measureNodes(flow);
    expect(
      placeObservedOrderLabels(layoutBoxFlow(flow), "TB", drawnGeometry(flow)),
    ).toEqual(MEASURED_PLACEMENTS);
    expect(placeObservedOrderLabels(layoutBoxFlow(flow), "TB")).not.toEqual(
      MEASURED_PLACEMENTS,
    );

    const before = mocks.reactFlowProps.mock.calls.length;
    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));
    const renders = mocks.reactFlowProps.mock.calls
      .slice(before)
      .map(([props]) => props);

    // Every render after the switch keeps the measured sizes, and every one
    // that draws the observed layer draws its chip from them: no render
    // falls back to the layout boxes.
    expect(renders.length).toBeGreaterThan(0);
    renders.forEach(({ nodes }) => {
      expect(
        nodes.map(({ measured }) => [measured?.width, measured?.height]),
      ).toEqual(
        flow.nodes.map((node) => [sizeOf(node).width, sizeOf(node).height]),
      );
    });
    const withLayer = renders.filter(({ edges }) =>
      edges.some((edge) => edge.type === "observedOrder"),
    );
    expect(withLayer.length).toBeGreaterThan(0);
    expect(withLayer.at(-1)).toBe(renders.at(-1));
    withLayer.forEach(({ edges }) => {
      expect(selfLoopsOf(edges)).toEqual(TRACE_SELF_LOOPS);
      expect(placementsOf(edges)).toEqual(MEASURED_PLACEMENTS);
    });
  });

  it("replaces the measured nodes when the graph data changes, so the chips are placed from the new nodes", () => {
    mocks.nodesInitialized = true;
    const onSelectSpan = vi.fn();
    const { rerender } = render(
      <TraceAgentGraph spans={TRACE} onSelectSpan={onSelectSpan} />,
    );
    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));
    const flow = asItRanFlow();
    measureNodes(flow);
    // Measured, the chip is placed from the drawn boxes.
    expect(placementsOf(latestFlowProps().edges)).toEqual(MEASURED_PLACEMENTS);

    // Only the data changes: the same node ids in the same places, so the
    // nodes state must not be kept on ids and positions alone.
    const next = asItRanFlow(TRACE_MORE_SEARCHES);
    expect(positionsOf(next.nodes)).toEqual(positionsOf(flow.nodes));
    rerender(
      <TraceAgentGraph
        spans={TRACE_MORE_SEARCHES}
        onSelectSpan={onSelectSpan}
      />,
    );

    // The nodes state now holds the new nodes, without the sizes measured
    // for the old ones, and the chip is placed from their layout boxes
    // until React Flow measures them again. Kept, the old nodes would carry
    // the old data and the measured sizes, and the "×11" chip, as wide as
    // "×10", would sit 17 px left of its default spot again.
    const { nodes, edges } = latestFlowProps();
    expect(nodes).toEqual(next.nodes);
    expect(nodes.map(({ measured }) => measured)).toEqual(
      next.nodes.map(() => undefined),
    );
    expect(selfLoopsOf(edges)).toEqual([[SEARCH, 11]]);
    const expected = placeObservedOrderLabels(layoutBoxFlow(next), "TB");
    expect(Object.keys(expected)).toEqual(["oe-0"]);
    expect(expected["oe-0"]).not.toEqual(MEASURED_PLACEMENTS["oe-0"]);
    expect(placementsOf(edges)).toEqual(expected);
  });

  it("replaces the measured nodes when the direction changes, so the chips are placed from the new layout", () => {
    // The trace panel always draws TB, so AgentGraph is rendered directly,
    // with the props the panel passes in "As it ran".
    mocks.nodesInitialized = true;
    const data = buildTraceGraph(TRACE);
    const observedOrderEdges = buildObservedOrderEdges(TRACE);
    const graphIn = (direction) => (
      <AgentGraph
        data={data}
        isLoading={false}
        direction={direction}
        observedOrderEdges={observedOrderEdges}
      />
    );
    const { rerender } = render(graphIn("TB"));
    const flow = asItRanFlow();
    measureNodes(flow);
    expect(placementsOf(latestFlowProps().edges)).toEqual(MEASURED_PLACEMENTS);

    // The same data and observed edges, laid out left to right instead: the
    // same node ids in other places.
    const next = asItRanFlow(TRACE, "LR");
    expect(positionsOf(next.nodes)).not.toEqual(positionsOf(flow.nodes));
    rerender(graphIn("LR"));

    // Kept, the old nodes would sit at their TB positions with the sizes
    // measured there.
    const { nodes, edges } = latestFlowProps();
    expect(nodes).toEqual(next.nodes);
    expect(nodes.map(({ measured }) => measured)).toEqual(
      next.nodes.map(() => undefined),
    );
    expect(selfLoopsOf(edges)).toEqual(TRACE_SELF_LOOPS);
    // The chip the TB measured boxes moved is not carried over: in LR the
    // search loop runs over the top of its node, clear of every label, so
    // the placement worked out for TB no longer applies.
    expect(placementsOf(edges)).not.toEqual(MEASURED_PLACEMENTS);
  });
});
