/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import AgentGraph, { buildFlowData } from "../AgentGraph";

vi.mock("@xyflow/react", async (importOriginal) => ({
  ...(await importOriginal()),
  ReactFlow: ({ nodes, nodeTypes }) => {
    const Node = nodeTypes.agentNode;
    return nodes.map((n) => <Node key={n.id} data={n.data} />);
  },
  Handle: () => null,
  useNodesInitialized: () => false,
  useStore: (selector) => selector({ nodes: [], domNode: null }),
  useReactFlow: () => ({}),
}));

const TRACE_NAME =
  "e2e-native-0a1b2c3d4e5f6a7b8c9d-1e2f3a4b5c6d7e8f9a0b-0-mfq9x2ab-copilot-known-1";

const node = (id, name, type) => ({
  id,
  name,
  type,
  span_count: 1,
  avg_latency_ms: 10,
  total_tokens: 0,
  total_cost: 0,
  error_count: 0,
  trace_count: 1,
});
const edge = (source, target) => ({
  source,
  target,
  transition_count: 1,
  avg_latency_ms: 0,
  total_tokens: 0,
  total_cost: 0,
  error_count: 0,
  trace_count: 1,
  is_self_loop: false,
});
const graph = (name) => ({
  nodes: [
    node("__start__", "Start", "start"),
    node("root", name, "llm"),
    node("__end__", "End", "end"),
  ],
  edges: [edge("__start__", "root"), edge("root", "__end__")],
});

const theme = createTheme();
const renderGraph = (fitLabels = true, name = TRACE_NAME) =>
  render(
    <ThemeProvider theme={theme}>
      <AgentGraph data={graph(name)} direction="TB" fitLabels={fitLabels} />
    </ThemeProvider>,
  );
const rootLabel = (name = TRACE_NAME) =>
  screen
    .getAllByTestId("graph-node-label")
    .find((el) => el.dataset.fullName === name);

describe("fitted Agent Graph node labels", () => {
  it("shortens a long trace name in the middle, keeping its end", () => {
    renderGraph();
    const text = rootLabel().textContent;
    expect(text.length).toBeLessThanOrEqual(28);
    expect(text).toMatch(/^e2e-native.*….*copilot-known-1$/);
  });

  it("leaves room for the distinguishing end of a wide name", () => {
    const wideName = `${"W".repeat(48)}-distinct-route`;
    const measureText = (text) => ({
      width: Array.from(text).reduce(
        (width, character) => width + (character === "W" ? 12 : 7),
        0,
      ),
    });
    vi.stubGlobal("CanvasRenderingContext2D", function CanvasContext() {});
    const getContext = vi
      .spyOn(HTMLCanvasElement.prototype, "getContext")
      .mockReturnValue({ measureText });
    try {
      renderGraph(true, wideName);
      const text = rootLabel(wideName).textContent;
      expect(text).toMatch(/^W+…-distinct-route$/);
      expect(measureText(text).width).toBeLessThanOrEqual(203);
    } finally {
      getContext.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it("renders the name on one line without wrapping", () => {
    renderGraph();
    const style = window.getComputedStyle(rootLabel());
    expect(style.whiteSpace).toBe("nowrap");
    expect(style.textOverflow).toBe("ellipsis");
    expect(style.overflow).toBe("hidden");
  });

  it("reserves a box sized to the name without adding rows", () => {
    const box = (name) =>
      buildFlowData(graph(name), "TB", null, { fitLabels: true }).nodes.find(
        (n) => n.id === "root",
      ).data;
    const short = box("llm_call");
    const long = box(TRACE_NAME);
    expect(long._boxH).toBe(short._boxH);
    expect(long._boxW).toBeGreaterThan(short._boxW);
    expect(long._boxW).toBeLessThanOrEqual(248);
  });

  it("draws the label in the normal text colour, not the type colour", () => {
    renderGraph();
    const probe = document.createElement("span");
    probe.style.color = theme.palette.text.primary;
    const color = window.getComputedStyle(rootLabel()).color;
    expect(color).toBe(probe.style.color);
    expect(color).not.toBe("rgb(37, 99, 235)");
  });

  it("keeps the full name in the hover card", async () => {
    renderGraph();
    fireEvent.mouseOver(rootLabel());
    expect(await screen.findByText(TRACE_NAME)).toBeInTheDocument();
  });

  it("keeps existing labels for other graph callers", () => {
    renderGraph(false);
    const label = screen.getByText(TRACE_NAME);
    expect(label).not.toHaveAttribute("data-full-name");
    expect(window.getComputedStyle(label).color).toBe("rgb(37, 99, 235)");
  });
});
