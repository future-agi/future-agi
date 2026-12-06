import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { TraceAgentGraph } from "src/components/traceDetail/TraceLeftPanel";
import {
  buildObservedOrderEdges,
  buildTraceGraph,
} from "src/components/traceDetail/buildTraceGraph";
import AgentGraph, { buildFlowData } from "../AgentGraph";
import { placeObservedOrderLabels } from "../observedOrderLabelLayout";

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

// search three times, then answer three times, one after another: each
// repeats itself, so each draws a self-loop with a "×2" chip. The two sit
// side by side on one row, and the left one's loop reaches into the right
// one's layout box.
const TRACE = [
  span("root", "Root", "agent", 0, 70, [
    span("s1", "search", "tool", 1, 9),
    span("s2", "search", "tool", 11, 19),
    span("s3", "search", "tool", 21, 29),
    span("a1", "answer", "llm", 31, 39),
    span("a2", "answer", "llm", 41, 49),
    span("a3", "answer", "llm", 51, 59),
  ]),
];

// TRACE with one more search: the same nodes, laid out in the same places,
// with other counts. search -> search is now seen three times.
const TRACE_MORE_SEARCHES = [
  span("root", "Root", "agent", 0, 80, [
    span("s1", "search", "tool", 1, 9),
    span("s2", "search", "tool", 11, 19),
    span("s3", "search", "tool", 21, 29),
    span("s4", "search", "tool", 31, 39),
    span("a1", "answer", "llm", 41, 49),
    span("a2", "answer", "llm", 51, 59),
    span("a3", "answer", "llm", 61, 69),
  ]),
];

// The flow AgentGraph builds for a trace in "As it ran", before placement.
const asItRanFlow = (trace = TRACE, direction = "TB") =>
  buildFlowData(
    buildTraceGraph(trace),
    direction,
    null,
    buildObservedOrderEdges(trace),
  );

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

// The observed self-loops among those edges, with their counts, so an empty
// placement map is never read off an edge list that lost the chips.
const selfLoopsOf = (edges) =>
  edges
    .filter(
      (edge) => edge.type === "observedOrder" && edge.source === edge.target,
    )
    .map((edge) => [edge.source, edge.data?.transition_count]);

// Each node's id and laid-out position, in node order.
const positionsOf = (nodes) => nodes.map(({ id, position }) => [id, position]);

// TRACE's two self-loops: search -> search and answer -> answer, each seen
// twice.
const TRACE_SELF_LOOPS = [
  ["tool:search", 2],
  ["llm:answer", 2],
];

const showAsItRan = () => {
  render(<TraceAgentGraph spans={TRACE} onSelectSpan={vi.fn()} />);
  fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));
};

// Drawn sizes: Start and Stop as small pills, every other node 90 x 44.
const sizeOf = (node) =>
  node.data?.type === "start" || node.data?.type === "end"
    ? { width: 44, height: 24 }
    : { width: 90, height: 44 };

// AgentNode's handles in TB: 1 px boxes on the middle of the bottom side
// (source) and of the top side (target).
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

// The same nodes as the placement pass should see them: each box at its
// position, edges leaving half a pixel below the box and arriving half a
// pixel above it, where React Flow puts the ends of an edge on those handles.
const drawnGeometry = (flow) =>
  new Map(
    flow.nodes.map((node) => {
      const { x, y } = node.position;
      const { width, height } = sizeOf(node);
      return [
        node.id,
        {
          rect: { left: x, right: x + width, top: y, bottom: y + height },
          source: { x: x + width / 2, y: y + height + 0.5 },
          target: { x: x + width / 2, y: y - 0.5 },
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

  it("hands React Flow no observed edges in the Structure view", () => {
    render(<TraceAgentGraph spans={TRACE} onSelectSpan={vi.fn()} />);

    const { edges } = latestFlowProps();
    expect(edges.length).toBeGreaterThan(0);
    expect(edges.some((edge) => edge.type === "observedOrder")).toBe(false);
  });

  it("places the chips from the layout boxes before React Flow has measured the nodes", () => {
    showAsItRan();

    const expected = placeObservedOrderLabels(asItRanFlow(), "TB");
    // The left loop's chip covers the right node's layout box, so it moves.
    expect(expected).not.toEqual({});
    expect(placementsOf(latestFlowProps().edges)).toEqual(expected);
  });

  it("places the chips again from the measured boxes and handles", () => {
    mocks.nodesInitialized = true;
    showAsItRan();
    const flow = asItRanFlow();
    const modelPlacements = placeObservedOrderLabels(flow, "TB");

    // Until the nodes state holds sizes, the layout boxes are used.
    expect(selfLoopsOf(latestFlowProps().edges)).toEqual(TRACE_SELF_LOOPS);
    expect(placementsOf(latestFlowProps().edges)).toEqual(modelPlacements);

    measureNodes(flow);

    const expected = placeObservedOrderLabels(flow, "TB", drawnGeometry(flow));
    const { edges } = latestFlowProps();
    // The same two labelled loops are still drawn after the sizes arrive.
    expect(selfLoopsOf(edges)).toEqual(TRACE_SELF_LOOPS);
    expect(placementsOf(edges)).toEqual(expected);
    // Drawn 90 px wide, the left node's handles sit 45 px in, and its loop's
    // chip stops 17 px short of the right node, so it keeps its default spot.
    expect(expected).toEqual({});
    expect(expected).not.toEqual(modelPlacements);
  });

  it("keeps the measured nodes when switching to As it ran, so the chips are placed only from the drawn boxes", () => {
    mocks.nodesInitialized = true;
    render(<TraceAgentGraph spans={TRACE} onSelectSpan={vi.fn()} />);
    const flow = asItRanFlow();
    // Structure and As it ran lay out the same nodes; measure them in
    // Structure.
    measureNodes(flow);
    const expected = placeObservedOrderLabels(flow, "TB", drawnGeometry(flow));
    expect(expected).toEqual({});
    expect(placeObservedOrderLabels(flow, "TB")).not.toEqual(expected);

    const before = mocks.reactFlowProps.mock.calls.length;
    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));
    const renders = mocks.reactFlowProps.mock.calls
      .slice(before)
      .map(([props]) => props);

    // Every render after the switch keeps the measured sizes, and every one
    // that draws the observed layer draws its chips from them: no render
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
      expect(placementsOf(edges)).toEqual(expected);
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
    // Measured, the chips are placed from the drawn boxes.
    expect(placementsOf(latestFlowProps().edges)).toEqual(
      placeObservedOrderLabels(flow, "TB", drawnGeometry(flow)),
    );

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
    // for the old ones, and the chips are placed from their layout boxes
    // until React Flow measures them again. Kept, the old nodes would carry
    // the old data and the measured sizes, and no chip would move.
    const { nodes, edges } = latestFlowProps();
    expect(nodes).toEqual(next.nodes);
    expect(nodes.map(({ measured }) => measured)).toEqual(
      next.nodes.map(() => undefined),
    );
    expect(selfLoopsOf(edges)).toEqual([
      ["tool:search", 3],
      ["llm:answer", 2],
    ]);
    const expected = placeObservedOrderLabels(next, "TB");
    expect(expected).not.toEqual({});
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
    expect(placementsOf(latestFlowProps().edges)).toEqual(
      placeObservedOrderLabels(flow, "TB", drawnGeometry(flow)),
    );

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
    expect(placementsOf(edges)).toEqual(placeObservedOrderLabels(next, "LR"));
  });
});
