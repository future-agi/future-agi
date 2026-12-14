import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { MockInstance } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { buildTraceGraph } from "../buildTraceGraph";

// The props the AgentGraph stub records, with only the fields these tests read.
type GraphStubProps = {
  data?: { path_edges?: unknown };
  observedOrderEdges?: unknown;
  [key: string]: unknown;
};

// One span-tree entry as the trace detail drawer receives it.
type SpanEntry = {
  observation_span: {
    id: string;
    name: string;
    observation_type: string;
    start_time: string;
    end_time: string;
    span_attributes: Record<string, unknown>;
  };
  children: SpanEntry[];
};

const mocks = vi.hoisted(() => ({
  graphProps: vi.fn<(props: GraphStubProps) => void>(),
}));

vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: (props: GraphStubProps) => {
    mocks.graphProps(props);
    return <div data-testid="agent-graph-stub" />;
  },
}));

import { TraceAgentGraph } from "../TraceLeftPanel";

const entry = (
  id: string,
  name: string,
  start: string,
  end: string,
  children: SpanEntry[] = [],
): SpanEntry => ({
  observation_span: {
    id,
    name,
    observation_type: "agent",
    start_time: start,
    end_time: end,
    span_attributes: {},
  },
  children,
});

// One root whose children ran strictly one after another: A, B, A, B.
const ABAB_TRACE: SpanEntry[] = [
  entry(
    "root",
    "root",
    "2026-08-06T10:00:00.000Z",
    "2026-08-06T10:00:10.000Z",
    [
      entry("a1", "A", "2026-08-06T10:00:01.000Z", "2026-08-06T10:00:02.000Z"),
      entry("b1", "B", "2026-08-06T10:00:02.000Z", "2026-08-06T10:00:03.000Z"),
      entry("a2", "A", "2026-08-06T10:00:03.000Z", "2026-08-06T10:00:04.000Z"),
      entry("b2", "B", "2026-08-06T10:00:04.000Z", "2026-08-06T10:00:05.000Z"),
    ],
  ),
];

const EXPECTED_OBSERVED_EDGES = [
  {
    source: "agent:A",
    target: "agent:B",
    transition_count: 2,
    trace_count: 1,
    is_self_loop: false,
    ordering_basis: "observed_start_order",
  },
  {
    source: "agent:B",
    target: "agent:A",
    transition_count: 1,
    trace_count: 1,
    is_self_loop: false,
    ordering_basis: "observed_start_order",
  },
];

const latestGraphProps = (): GraphStubProps => {
  const props = mocks.graphProps.mock.calls.at(-1)?.[0];
  if (!props) throw new Error("AgentGraph stub was never rendered");
  return props;
};

describe("TraceAgentGraph structure / as-it-ran toggle", () => {
  let setItemSpy: MockInstance<Storage["setItem"]>;

  beforeEach(() => {
    mocks.graphProps.mockClear();
    setItemSpy = vi.spyOn(Storage.prototype, "setItem");
  });

  afterEach(() => {
    setItemSpy.mockRestore();
  });

  it("defaults to Structure and passes no observed edges", () => {
    render(<TraceAgentGraph spans={ABAB_TRACE} onSelectSpan={vi.fn()} />);

    expect(screen.getByTestId("agent-graph-view-toggle")).toBeInTheDocument();
    expect(screen.getByTestId("agent-graph-view-structure")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByTestId("agent-graph-view-as-it-ran")).toHaveAttribute(
      "aria-selected",
      "false",
    );

    const props = latestGraphProps();
    expect(props.observedOrderEdges).toBeUndefined();
    expect(props.data).toEqual(buildTraceGraph(ABAB_TRACE));
  });

  it("passes the A,B,A,B observed edges in As it ran and removes them on switching back", () => {
    render(<TraceAgentGraph spans={ABAB_TRACE} onSelectSpan={vi.fn()} />);
    const topology = buildTraceGraph(ABAB_TRACE);

    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));

    expect(screen.getByTestId("agent-graph-view-as-it-ran")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    let props = latestGraphProps();
    expect(props.observedOrderEdges).toEqual(EXPECTED_OBSERVED_EDGES);
    expect(props.data).toEqual(topology);
    expect(props.data?.path_edges).toEqual([]);

    fireEvent.click(screen.getByTestId("agent-graph-view-structure"));

    expect(screen.getByTestId("agent-graph-view-structure")).toHaveAttribute(
      "aria-selected",
      "true",
    );
    props = latestGraphProps();
    expect(props.observedOrderEdges).toBeUndefined();
    expect(props.data).toEqual(topology);
  });

  it("keeps the toggle state local (no localStorage writes)", () => {
    render(<TraceAgentGraph spans={ABAB_TRACE} onSelectSpan={vi.fn()} />);

    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));
    fireEvent.click(screen.getByTestId("agent-graph-view-structure"));

    expect(setItemSpy).not.toHaveBeenCalled();
  });

  it("shows the empty caption only in As it ran when no sibling ran after another", () => {
    // A and B overlap in time, so the edge rule yields no observed edges.
    const PARALLEL_TRACE: SpanEntry[] = [
      entry(
        "root",
        "root",
        "2026-08-06T10:00:00.000Z",
        "2026-08-06T10:00:10.000Z",
        [
          entry(
            "a1",
            "A",
            "2026-08-06T10:00:01.000Z",
            "2026-08-06T10:00:03.000Z",
          ),
          entry(
            "b1",
            "B",
            "2026-08-06T10:00:02.000Z",
            "2026-08-06T10:00:04.000Z",
          ),
        ],
      ),
    ];
    render(<TraceAgentGraph spans={PARALLEL_TRACE} onSelectSpan={vi.fn()} />);

    expect(screen.queryByTestId("observed-order-empty")).toBeNull();

    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));

    expect(latestGraphProps().observedOrderEdges).toEqual([]);
    expect(screen.getByTestId("observed-order-empty")).toHaveTextContent(
      "No sequential steps in this trace",
    );

    fireEvent.click(screen.getByTestId("agent-graph-view-structure"));

    expect(screen.queryByTestId("observed-order-empty")).toBeNull();
  });

  it("does not show the empty caption when observed edges exist", () => {
    render(<TraceAgentGraph spans={ABAB_TRACE} onSelectSpan={vi.fn()} />);

    fireEvent.click(screen.getByTestId("agent-graph-view-as-it-ran"));

    expect(latestGraphProps().observedOrderEdges).toEqual(
      EXPECTED_OBSERVED_EDGES,
    );
    expect(screen.queryByTestId("observed-order-empty")).toBeNull();
  });

  it("selects a node's spans when AgentGraph passes the clicked node's data", () => {
    const onSelectSpan = vi.fn();
    render(<TraceAgentGraph spans={ABAB_TRACE} onSelectSpan={onSelectSpan} />);
    const onNodeClick = latestGraphProps().onNodeClick as (
      node: unknown,
    ) => void;

    // AgentGraph calls onNodeClick(node.data), the graph node object.
    const nodeA = buildTraceGraph(ABAB_TRACE).nodes.find(
      (node: { id: string }) => node.id === "agent:A",
    );
    onNodeClick(nodeA);
    onNodeClick(nodeA);
    expect(onSelectSpan.mock.calls).toEqual([["a1"], ["a2"]]);
  });

  it("renders nothing, including no toggle, for an empty trace", () => {
    render(<TraceAgentGraph spans={[]} onSelectSpan={vi.fn()} />);

    expect(screen.queryByTestId("agent-graph-view-toggle")).toBeNull();
    expect(screen.queryByTestId("agent-graph-stub")).toBeNull();
    expect(mocks.graphProps).not.toHaveBeenCalled();
  });
});
