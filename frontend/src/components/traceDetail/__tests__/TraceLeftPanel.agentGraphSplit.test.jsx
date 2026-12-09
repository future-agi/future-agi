import { afterEach, describe, it, expect, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import LeftPanelSplit from "../TraceLeftPanel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
const mock = vi.hoisted(() => ({ rows: 0, panHint: false, graphProps: {} }));
vi.mock("../TraceTreeV2", () => ({
  default: () => (
    <div data-testid="trace-tree">
      {Array.from({ length: mock.rows }, (_, i) => (
        <div key={i} role="treeitem" aria-selected={false} />
      ))}
    </div>
  ),
}));
vi.mock("../SpanTreeTimeline", () => ({
  default: () => <div data-testid="span-timeline" />,
}));
vi.mock("src/sections/projects/LLMTracing/GraphSection/AgentGraph", () => ({
  default: (props) => {
    mock.graphProps = props;
    return (
      <div data-testid="agent-graph">
        {mock.panHint && <span data-testid="agent-graph-more" />}
      </div>
    );
  },
}));
vi.mock("../buildTraceGraph", () => ({
  buildTraceGraph: () => ({
    nodes: [{ id: "agent" }],
    edges: [],
    nodeToSpanIds: { agent: ["agent"] },
  }),
}));

const spans = [
  {
    observation_span: {
      id: "agent",
      name: "invoke_agent",
      observation_type: "agent",
      status: "OK",
    },
    children: [],
  },
];

const onSelectSpan = vi.fn();
const setVisibleMetrics = vi.fn();
const panel = (showAgentGraph, options = {}) => (
  <LeftPanelSplit
    viewMode="tree"
    spans={spans}
    selectedSpanId="agent"
    onSelectSpan={onSelectSpan}
    visibleMetrics={{}}
    setVisibleMetrics={setVisibleMetrics}
    showAgentGraph={showAgentGraph}
    {...options}
  />
);

// The split panes carry no labels; reach each one from the content it holds.
const treePane = () => screen.getByTestId("trace-tree").parentElement;
const graphPane = () =>
  screen.getByText("Agent Graph").parentElement.parentElement;

describe("trace left panel agent graph split", () => {
  it("shows the agent graph at half height when it is turned on after mounting hidden", () => {
    // A saved "Show agent graph = off" default mounts the panel hidden; the
    // Display switch, Reset and saved views then turn it on without a remount.
    const { rerender } = render(panel(false));
    expect(screen.queryByText("Agent Graph")).not.toBeInTheDocument();
    expect(treePane()).toHaveStyle({ height: "100%" });

    rerender(panel(true));
    expect(screen.getByTestId("agent-graph")).toBeInTheDocument();
    expect(treePane()).toHaveStyle({ height: "50%" });
    expect(graphPane()).toHaveStyle({ height: "50%" });
  });

  it("opens with the tree and the agent graph sharing the panel", () => {
    render(panel(true));
    expect(treePane()).toHaveStyle({ height: "50%" });
    expect(graphPane()).toHaveStyle({ height: "50%" });
  });

  it("gives the tree the full panel while the graph is off and restores the split", () => {
    const { rerender } = render(panel(true));

    rerender(panel(false));
    expect(screen.queryByText("Agent Graph")).not.toBeInTheDocument();
    expect(treePane()).toHaveStyle({ height: "100%" });

    rerender(panel(true));
    expect(treePane()).toHaveStyle({ height: "50%" });
    expect(graphPane()).toHaveStyle({ height: "50%" });
  });
});

// Supply the layout jsdom does not calculate. The toolbar is 40 px tall,
// and row heights can change as the root wraps or metrics are hidden.
const layout = (
  panelHeight = 700,
  { width = 245, rowHeight = 40, rootHeight = rowHeight } = {},
) => {
  const content = screen.getByTestId("trace-tree");
  const container = treePane().parentElement;
  const rows = Array.from(content.querySelectorAll('[role="treeitem"]'));
  const rowBottom = (i) => 40 + rootHeight + i * rowHeight;
  const setHeight = (el, height) => {
    Object.defineProperty(el, "offsetHeight", {
      configurable: true,
      value: height,
    });
  };
  setHeight(container, panelHeight);
  setHeight(screen.getByText("Agent Graph"), 27);
  container.getBoundingClientRect = () => ({ width });
  Object.defineProperty(content, "offsetHeight", {
    configurable: true,
    get: () => {
      const count = content.querySelectorAll('[role="treeitem"]').length;
      return count ? rowBottom(count - 1) : 40;
    },
  });
  content.getBoundingClientRect = () => ({ top: 0 });
  rows.forEach((row, i) => {
    row.getBoundingClientRect = () => ({ bottom: rowBottom(i) });
  });
};

const mockResize = () => {
  let notifyResize;
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback) {
        notifyResize = callback;
      }

      observe() {}

      disconnect() {}
    },
  );
  return () => act(() => notifyResize());
};

const graphNeeds = (height) => act(() => mock.graphProps.onFitHeight(height));

afterEach(() => {
  mock.rows = 0;
  mock.panHint = false;
  mock.graphProps = {};
  vi.unstubAllGlobals();
});

describe("trace left panel tree height", () => {
  it("keeps every row of a short trace in view beside a graph that pans", () => {
    mock.rows = 5;
    mock.panHint = true;
    render(panel(true));
    layout();
    expect(mock.graphProps.fitOnResize).toBe(true);
    graphNeeds(null);
    expect(treePane()).toHaveStyle({ height: "240px" });
    expect(graphPane()).toHaveStyle({ flexGrow: "1" });
  });

  it("sizes to the tree when the graph's pan hint arrives after the fit report", async () => {
    mock.rows = 5;
    render(panel(true));
    graphNeeds(null);
    expect(treePane()).toHaveStyle({ height: "50%" });

    layout();
    const hint = document.createElement("span");
    hint.dataset.testid = "agent-graph-more";
    await act(async () => {
      screen.getByTestId("agent-graph").append(hint);
    });
    expect(treePane()).toHaveStyle({ height: "240px" });
  });

  it("sizes a short tree to its rows and gives the graph the rest", () => {
    mock.rows = 2;
    render(panel(true));
    layout(900);
    graphNeeds(326);
    expect(treePane()).toHaveStyle({ height: "120px" });
    expect(graphPane()).toHaveStyle({ flexGrow: "1" });
  });

  it("keeps the split steady while rows are filtered, collapsed or restored", () => {
    const notifyResize = mockResize();
    mock.rows = 5;
    const { rerender } = render(panel(true));
    const measureTree = () => {
      layout();
      notifyResize();
    };
    measureTree();
    expect(treePane()).toHaveStyle({ height: "240px" });

    for (const rows of [1, 3, 5]) {
      mock.rows = rows;
      rerender(panel(true));
      measureTree();
      expect(treePane()).toHaveStyle({ height: "240px" });
      expect(graphPane()).toHaveStyle({ flexGrow: "1" });
    }
  });

  it("keeps the divider on a row edge when widening unwraps the root name", () => {
    const notifyResize = mockResize();
    mock.rows = 10;
    render(panel(true));
    layout(700, { width: 245, rootHeight: 56 });
    notifyResize();
    expect(treePane()).toHaveStyle({ height: "296px" });

    layout(700, { width: 300, rootHeight: 40 });
    notifyResize();
    expect(treePane()).toHaveStyle({ height: "280px" });
  });

  it("keeps the divider on a row edge when hiding metrics shortens the rows", () => {
    const notifyResize = mockResize();
    mock.rows = 15;
    const { rerender } = render(
      panel(true, { visibleMetrics: { latency: true } }),
    );
    layout();
    notifyResize();
    expect(treePane()).toHaveStyle({ height: "280px" });

    layout(700, { rowHeight: 28 });
    rerender(panel(true, { visibleMetrics: { latency: false } }));
    notifyResize();
    expect(treePane()).toHaveStyle({ height: "292px" });
  });

  it("fits the tree again for a different trace", () => {
    mock.rows = 5;
    const { rerender } = render(panel(true));
    layout();
    graphNeeds(null);
    expect(treePane()).toHaveStyle({ height: "240px" });

    mock.rows = 2;
    const nextSpans = [{ observation_span: { id: "new-agent" }, children: [] }];
    rerender(panel(true, { spans: nextSpans, selectedSpanId: "new-agent" }));
    layout();
    graphNeeds(null);
    expect(treePane()).toHaveStyle({ height: "120px" });
  });

  it.each([
    { direction: "up", delta: -1 },
    { direction: "down", delta: 1 },
  ])(
    "moves $direction from a fitted divider below 25% without jumping",
    ({ delta }) => {
      const panelHeight = 900;
      const panelTop = 173;
      const treeHeight = 120;
      mock.rows = 2;
      const { rerender } = render(panel(true));
      layout(panelHeight);
      graphNeeds(326);
      expect(treePane()).toHaveStyle({ height: `${treeHeight}px` });

      const divider = graphPane().previousElementSibling;
      treePane().parentElement.getBoundingClientRect = () => ({
        top: panelTop,
        height: panelHeight,
      });
      divider.getBoundingClientRect = () => ({
        top: panelTop + treeHeight,
        height: 6,
      });
      const startY = panelTop + treeHeight + 2;
      fireEvent.mouseDown(divider, { clientY: startY });
      fireEvent.mouseMove(document, { clientY: startY + delta });
      fireEvent.mouseUp(document);

      const treePercent = (100 * (treeHeight + delta)) / panelHeight;
      expect(parseFloat(getComputedStyle(treePane()).height)).toBeCloseTo(
        treePercent,
      );
      expect(parseFloat(getComputedStyle(graphPane()).height)).toBeCloseTo(
        100 - treePercent,
      );

      rerender(panel(false));
      rerender(panel(true));
      expect(parseFloat(getComputedStyle(treePane()).height)).toBeCloseTo(
        treePercent,
      );
      expect(mock.graphProps.onFitHeight).toBeUndefined();
    },
  );

  it("opts phones into sibling labels without changing the split or fitting the graph", () => {
    mock.rows = 5;
    mock.panHint = true;
    const { rerender } = render(panel(true, { resizable: false }));
    layout();
    expect(mock.graphProps.siblingLabels).toBe(true);
    expect(mock.graphProps.fitOnResize).toBeUndefined();
    expect(mock.graphProps.onFitHeight).toBeUndefined();
    expect(treePane()).toHaveStyle({ height: "50%" });
    expect(graphPane()).toHaveStyle({ height: "50%" });

    rerender(panel(true));
    expect(mock.graphProps.siblingLabels).not.toBe(true);
    expect(mock.graphProps.fitLabels).toBe(true);
  });

  it.each([true, false])(
    "opts into keyboard span selection when resizable is %s",
    (resizable) => {
      const selectSpan = vi.fn();
      render(panel(true, { onSelectSpan: selectSpan, resizable }));
      mock.graphProps.onNodeClick({ id: "agent" });
      expect(selectSpan).toHaveBeenCalledWith("agent");
      expect(mock.graphProps.keyboardNodeActivation).toBe(true);
    },
  );
});
