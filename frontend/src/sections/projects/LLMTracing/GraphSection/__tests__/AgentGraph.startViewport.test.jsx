import React from "react";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AgentGraph, {
  TOOLBAR_ZONE,
  panelFitViewport,
  panelStartViewport,
} from "../AgentGraph";

const flow = vi.hoisted(() => ({
  pane: { width: 360, height: 200, nodes: [] },
  api: null,
}));
vi.mock("@xyflow/react", async (importOriginal) => ({
  ...(await importOriginal()),
  // Only the initial viewport calculation needs to run here.
  // eslint-disable-next-line react/prop-types
  ReactFlow: ({ children }) => <div>{children}</div>,
  useNodesInitialized: () => true,
  useReactFlow: () => flow.api,
  useStore: (selector) => selector(flow.pane),
}));

const node = (id, type, x, y, w = 160, h = 40) => ({
  id,
  data: { type },
  position: { x, y },
  width: w,
  height: h,
});

const boundsOf = (nodes) => {
  const x = Math.min(...nodes.map((n) => n.position.x));
  const y = Math.min(...nodes.map((n) => n.position.y));
  const x1 = Math.max(...nodes.map((n) => n.position.x + n.width));
  const y1 = Math.max(...nodes.map((n) => n.position.y + n.height));
  return { x, y, width: x1 - x, height: y1 - y };
};

const screenRect = (n, view) => {
  const left = view.x + n.position.x * view.zoom;
  const top = view.y + n.position.y * view.zoom;
  return {
    left,
    top,
    right: left + n.width * view.zoom,
    bottom: top + n.height * view.zoom,
  };
};

const underToolbar = (n, view, paneWidth) => {
  const r = screenRect(n, view);
  return (
    r.right > paneWidth - TOOLBAR_ZONE.width &&
    r.left < paneWidth &&
    r.top < TOOLBAR_ZONE.height &&
    r.bottom > 0
  );
};

// The actual hint box is about 160 × 22 px, inset 8 px from two edges.
const underHint = (n, view, H) => {
  const r = screenRect(n, view);
  return r.left < 168 && r.right > 8 && r.top < H - 8 && r.bottom > H - 30;
};

const inPane = (n, view, W, H) => {
  const r = screenRect(n, view);
  return r.left >= 0 && r.right <= W && r.top >= 0 && r.bottom <= H;
};

const OPTS = { readingZoom: 0.92, headMinZoom: 0.8 };

// Start and the first three branches, with one branch continuing below them.
const gemini = () => [
  node("start", "start", 300, 0, 50, 32),
  node("c1", "llm", 0, 82, 200, 62),
  node("c2", "tool", 225, 82, 200, 62),
  node("c3", "tool", 450, 82, 200, 62),
  node("leaf", "tool", 225, 194, 200, 62),
  node("end", "end", 300, 306, 50, 32),
];

const startView = (nodes, width, height = 200) =>
  panelStartViewport(nodes, boundsOf(nodes), width, height, OPTS);

describe("panelStartViewport", () => {
  it("fits Start and every first-level child when they fit at 0.8", () => {
    const nodes = gemini();
    const W = 600;
    const view = startView(nodes, W);

    expect(view.zoom).toBeGreaterThanOrEqual(0.8);
    expect(view.zoom).toBeLessThanOrEqual(0.92);
    for (const n of nodes.slice(0, 4)) {
      expect(inPane(n, view, W, 200)).toBe(true);
    }
  });

  it("centres the first-level children when they cannot fit at 0.8", () => {
    const nodes = gemini();
    const W = 360;
    // Give the first row room above the hint so it doesn't need to slide.
    const view = startView(nodes, W, 400);

    expect(view.zoom).toBeCloseTo(0.92, 5);
    // As much of the row is cut on the left as on the right.
    expect(
      screenRect(nodes[1], view).left + screenRect(nodes[3], view).right,
    ).toBeCloseTo(W, 5);
    expect(inPane(nodes[0], view, W, 200)).toBe(true);
  });

  it("never puts a node under the toolbar corner", () => {
    const nodes = gemini();
    for (const W of [300, 360, 420, 600, 900]) {
      const view = startView(nodes, W);
      expect(nodes.some((n) => underToolbar(n, view, W))).toBe(false);
    }
  });

  it("keeps the drag hint and the toolbar clear while Start stays visible", () => {
    const nodes = gemini();
    for (const W of [300, 344, 360, 420]) {
      for (let H = 200; H <= 460; H += 10) {
        const view = startView(nodes, W, H);
        for (const n of nodes) {
          expect(underHint(n, view, H), `${n.id} at ${W}×${H}`).toBe(false);
          expect(underToolbar(n, view, W), `${n.id} at ${W}×${H}`).toBe(false);
        }
        expect(inPane(nodes[0], view, W, H), `Start at ${W}×${H}`).toBe(true);
      }
    }
  });

  it("keeps the early steps clear of the hint in a shallow pane at the readable minimum", () => {
    const nodes = [
      node("start", "start", 204, 0, 72, 32),
      node("root", "agent", 116, 82, 248, 45),
      node("c1", "llm", 0, 177, 96, 45),
      node("c2", "chain", 121, 177, 187, 45),
      node("c3", "llm", 333, 177, 157, 45),
      node("leaf", "tool", 166, 272, 114, 45),
    ];
    const W = 344;
    const H = 230;
    const view = startView(nodes, W, H);
    expect(view.zoom).toBeCloseTo(0.8);
    expect(inPane(nodes[0], view, W, H)).toBe(true);
    expect(inPane(nodes[1], view, W, H)).toBe(true);
    expect(nodes.some((n) => underToolbar(n, view, W))).toBe(false);
    expect(nodes.some((n) => underHint(n, view, H))).toBe(false);
  });

  it("keeps the first three branches above the hint in a 431 by 220 pane", () => {
    const nodes = [
      node("start", "start", 214, 0, 72, 32),
      node("root", "agent", 125, 82, 248, 45),
      node("llm_call", "llm", 0, 177, 104, 45),
      node("schedule_tool_calls", "chain", 129, 177, 187, 45),
      node("llm_call_second", "llm", 341, 177, 157, 45),
      node("tool_call", "tool", 166, 272, 112, 45),
      node("end", "end", 213, 367, 72, 32),
    ];
    const W = 431;
    const H = 220;
    const view = startView(nodes, W, H);

    expect(view.zoom).toBeGreaterThanOrEqual(0.8);
    // The hint is needed: later nodes are below the fold.
    expect(inPane(nodes[6], view, W, H)).toBe(false);
    for (const n of nodes.slice(0, 5)) {
      expect(inPane(n, view, W, H), n.id).toBe(true);
    }
    for (const n of nodes) {
      expect(underHint(n, view, H), n.id).toBe(false);
      expect(underToolbar(n, view, W), n.id).toBe(false);
    }
  });

  it("moves Start out from under the toolbar in a narrow pane", () => {
    const nodes = [
      node("wide", "agent", 0, 60, 400, 40),
      node("start", "start", 330, 0, 70, 32),
    ];
    const W = 300;
    const view = startView(nodes, W);
    expect(nodes.some((n) => underToolbar(n, view, W))).toBe(false);
    expect(inPane(nodes[1], view, W, 200)).toBe(true);
  });
});

describe("panelFitViewport", () => {
  it("keeps React Flow's plain fit when the corner is clear", () => {
    const nodes = [node("start", "start", 0, 0), node("a", "agent", 0, 100)];
    const { shifted } = panelFitViewport(nodes, boundsOf(nodes), 800, 240, {
      minZoom: 0.8,
      maxZoom: 1.3,
      padding: 0.1,
    });
    expect(shifted).toBe(false);
  });

  it("fits below the toolbar when a fitted node would sit under it", () => {
    const nodes = [
      node("start", "start", 250, 0, 50, 32),
      node("a", "agent", 0, 82, 200, 62),
      node("b", "agent", 350, 82, 200, 62),
      node("top-right", "agent", 400, 0, 150, 32),
    ];
    const W = 560;
    const H = 170;
    const { view, shifted } = panelFitViewport(nodes, boundsOf(nodes), W, H, {
      minZoom: 0.5,
      maxZoom: 1.3,
      padding: 0.1,
    });
    expect(shifted).toBe(true);
    for (const n of nodes) {
      expect(underToolbar(n, view, W)).toBe(false);
      expect(inPane(n, view, W, H)).toBe(true);
    }
  });
});

const graphData = {
  nodes: [
    {
      id: "start",
      name: "Start",
      type: "start",
      span_count: 0,
      avg_latency_ms: 0,
      total_tokens: 0,
      total_cost: 0,
      error_count: 0,
      trace_count: 1,
    },
  ],
  edges: [],
};

beforeEach(() => {
  flow.pane = { width: 360, height: 200, nodes: gemini() };
  flow.api = {
    viewportInitialized: true,
    getNodes: () => flow.pane.nodes,
    getNodesBounds: boundsOf,
    setViewport: vi.fn(),
  };
});

it("opens at a reading size, counts clipped steps, and refits when the pane grows", () => {
  const onFitHeight = vi.fn();
  const graph = (
    <AgentGraph
      data={graphData}
      direction="TB"
      fitOnResize
      onFitHeight={onFitHeight}
    />
  );
  const { rerender } = render(graph);
  const opening = flow.api.setViewport.mock.lastCall[0];
  expect(opening.zoom).toBe(0.92);
  expect(inPane(flow.pane.nodes[0], opening, 360, 200)).toBe(true);
  expect(screen.getByTestId("agent-graph-more")).toHaveTextContent(
    "+4 more · drag to pan",
  );
  expect(onFitHeight).toHaveBeenLastCalledWith(null);

  flow.pane = { ...flow.pane, width: 900, height: 450 };
  // Use fresh JSX so the mocked store selectors re-read the pane dimensions.
  rerender(React.cloneElement(graph));
  const fitted = flow.api.setViewport.mock.lastCall[0];
  expect(fitted.zoom).toBeGreaterThan(0.92);
  expect(flow.pane.nodes.every((n) => inPane(n, fitted, 900, 450))).toBe(true);
  expect(screen.queryByTestId("agent-graph-more")).not.toBeInTheDocument();
  expect(onFitHeight).toHaveBeenLastCalledWith(expect.any(Number));
});
