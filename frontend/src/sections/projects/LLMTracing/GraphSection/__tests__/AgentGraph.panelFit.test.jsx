import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { getNodesBounds } from "@xyflow/react";
import AgentGraph, { buildFlowData, panelFitViewport } from "../AgentGraph";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const ROOT = "walk4-root-agent-run-mx057otr";
const ANSWER = "walk4-child-llm-answer-mx057otr";
const REVIEW = "walk4-child-llm-review-mx057otr";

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
const graphWithSiblings = (answer = ANSWER, review = REVIEW) => ({
  nodes: [
    node("start", "Start", "start"),
    node("root", ROOT, "agent"),
    node("answer", answer, "llm"),
    node("review", review, "llm"),
    node("end", "End", "end"),
  ],
  edges: [
    edge("start", "root"),
    edge("root", "answer"),
    edge("root", "review"),
    edge("answer", "end"),
    edge("review", "end"),
  ],
});
const graph = graphWithSiblings();
const measureByCharacters = (text) => Array.from(text).length * 7;
const fitGraph = (data = graph, measureFitText = measureByCharacters) =>
  buildFlowData(data, "TB", null, { fitLabels: true, measureFitText }).nodes;
const renderedNode = (id) => screen.getByTestId(`rf__node-${id}`);
const nodeX = (id) =>
  parseFloat(renderedNode(id).style.transform.slice("translate(".length));

const fitViewport = (nodes, width, height) => {
  const measured = nodes.map((n) => ({
    ...n,
    width: n.data._boxW,
    height: n.data._boxH,
  }));
  return panelFitViewport(measured, getNodesBounds(measured), width, height, {
    minZoom: 0,
    maxZoom: 1.3,
    padding: 0.1,
  }).view;
};

const wideAnswer = "walk4-abcdefghijklmnopWXYZ-tail";
const wideReview = "walk4-abcdefghijklmnopQRST-tail";
const wideGraph = graphWithSiblings(wideAnswer, wideReview);
const measureWideGlyphs = (text) =>
  Array.from(text).reduce((width, ch) => width + (ch === "W" ? 35 : 11), 0);

describe("trace panel graph label fitting", () => {
  it("caps the two siblings and fits the whole graph in a default desktop pane", () => {
    const nodes = fitGraph();
    const siblings = nodes.filter((n) => ["answer", "review"].includes(n.id));
    expect(siblings.map((n) => n.data._shortLabel)).toEqual([
      "…answer-mx057otr",
      "…review-mx057otr",
    ]);
    for (const sibling of siblings) {
      expect(sibling.data._boxW).toBeLessThanOrEqual(176);
    }
    expect(fitViewport(nodes, 344, 543).zoom).toBeGreaterThanOrEqual(0.8);
  });

  it("keeps the root and an only child on the original fitted label rule", () => {
    const nodes = fitGraph();
    expect(nodes.find((n) => n.id === "root").data._shortLabel).toBe(
      "walk4-root-…nt-run-mx057otr",
    );
    const onlyChild = fitGraph({
      nodes: graph.nodes.filter((n) => n.id !== "review"),
      edges: graph.edges.filter(
        (e) => e.source !== "review" && e.target !== "review",
      ),
    });
    expect(onlyChild.find((n) => n.id === "answer").data._shortLabel).toBe(
      "walk4-child…answer-mx057otr",
    );
  });

  it("retries against the fitted text width without losing the differing glyph", () => {
    const answer = fitGraph(wideGraph, measureWideGlyphs).find(
      (n) => n.id === "answer",
    ).data;
    expect(measureWideGlyphs("…WXYZ-tail")).toBeGreaterThan(130);
    expect(answer._shortLabel).toBe("…WXYZ…ail");
    expect(measureWideGlyphs(answer._shortLabel)).toBeLessThanOrEqual(130);
    expect(answer._boxW).toBeLessThanOrEqual(176);
  });

  it("keeps full accessible names and hides the shortened fitted labels", () => {
    expect(fitGraph().map((n) => n.ariaLabel)).toEqual(
      graph.nodes.map((n) => n.name),
    );
    render(<AgentGraph data={graph} fitLabels direction="TB" />);
    const card = renderedNode("answer");
    expect(card).toHaveAttribute("role", "group");
    expect(card).toHaveAttribute("aria-label", ANSWER);
    const label = within(card).getByText("…answer-mx057otr");
    expect(label).toHaveAttribute("aria-hidden", "true");
    expect(label).toHaveAttribute("data-full-name", ANSWER);
  });

  it("keeps plain labels and 140 px layout boxes without an opt-in", () => {
    render(<AgentGraph data={graph} direction="TB" />);
    expect(
      within(renderedNode("answer")).getByText(ANSWER),
    ).toBeInTheDocument();
    expect(
      within(renderedNode("review")).getByText(REVIEW),
    ).toBeInTheDocument();
    // Dagre leaves 25 px between the two 140 px layout boxes on this row.
    expect(Math.abs(nodeX("answer") - nodeX("review"))).toBe(165);
  });

  it("shows distinct phone labels without resizing boxes or shortening the root", () => {
    render(<AgentGraph data={graph} direction="TB" siblingLabels />);
    const card = renderedNode("answer");
    const label = within(card).getByText("…answer…57otr");
    expect(label).toHaveAttribute("aria-hidden", "true");
    expect(label).toHaveAttribute("data-full-name", ANSWER);
    expect(card).toHaveAttribute("aria-label", ANSWER);
    expect(
      within(renderedNode("review")).getByText("…review…57otr"),
    ).toBeInTheDocument();
    expect(within(renderedNode("root")).getByText(ROOT)).not.toHaveAttribute(
      "aria-hidden",
    );
    expect(Math.abs(nodeX("answer") - nodeX("review"))).toBe(165);
  });

  it("retries against the phone text width but keeps the differing glyph", () => {
    const answer = buildFlowData(wideGraph, "TB", null, {
      siblingLabels: true,
      measureFitText: measureWideGlyphs,
    }).nodes.find((n) => n.id === "answer").data;
    expect(answer._shortLabel).toBe("…WX…il");
    expect(measureWideGlyphs(answer._shortLabel)).toBeLessThanOrEqual(100);
  });

  it("keeps wrapped labels even when sibling labels are enabled", () => {
    render(<AgentGraph data={graph} direction="TB" wrapLabels siblingLabels />);
    expect(
      within(renderedNode("answer")).getByText(ANSWER),
    ).toBeInTheDocument();
    expect(
      within(renderedNode("review")).getByText(REVIEW),
    ).toBeInTheDocument();
  });

  it("activates an opted-in card with Enter and Space through the same handler as click", () => {
    const onNodeClick = vi.fn();
    render(
      <AgentGraph
        data={graph}
        direction="TB"
        siblingLabels
        onNodeClick={onNodeClick}
        keyboardNodeActivation
      />,
    );
    const card = renderedNode("answer");
    expect(card).toHaveAttribute("tabindex", "0");
    fireEvent.click(card);
    expect(onNodeClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "answer" }),
    );
    const [clicked] = onNodeClick.mock.calls[0];
    fireEvent.keyDown(card, { key: "Enter" });
    fireEvent.keyDown(card, { key: " " });
    fireEvent.keyDown(card, { key: " ", repeat: true });
    fireEvent.keyDown(renderedNode("start"), { key: "Enter" });
    expect(onNodeClick.mock.calls).toEqual([[clicked], [clicked], [clicked]]);
  });

  it.each([
    ["Enter", "Enter"],
    ["Space", " "],
  ])("does not handle %s on a card without the keyboard opt-in", (_, key) => {
    const onNodeClick = vi.fn();
    render(<AgentGraph data={graph} onNodeClick={onNodeClick} />);
    const card = renderedNode("answer");
    const keyWasNotCanceled = fireEvent.keyDown(card, { key });
    expect(onNodeClick).not.toHaveBeenCalled();
    expect(keyWasNotCanceled).toBe(true);
    fireEvent.click(card);
    expect(onNodeClick).toHaveBeenCalledWith(
      expect.objectContaining({ id: "answer" }),
    );
  });

  it("preserves the keyboard opt-in in the expanded graph", () => {
    const onNodeClick = vi.fn();
    render(
      <AgentGraph
        data={graph}
        fitLabels
        onNodeClick={onNodeClick}
        expandLabel="Expand"
        keyboardNodeActivation
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Expand" }));
    const dialog = screen.getByRole("dialog");
    const card = within(dialog).getByTestId("rf__node-answer");
    fireEvent.keyDown(card, { key: "Enter" });
    expect(onNodeClick).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ id: "answer" }),
    );
  });
});
