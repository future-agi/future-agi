/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import NodeSelectionPanel from "../../AgentBuilder/NodeSelectionPanel";
import { templatesToPaletteCards } from "../templateShape";
import { ALL_TEMPLATES } from "./fixtures";

vi.mock("../../AgentBuilder/hooks/useAddNodeOptimistic", () => ({
  default: () => ({ addNode: vi.fn() }),
}));
vi.mock("@xyflow/react", () => ({
  useReactFlow: () => ({ setCenter: vi.fn(), getZoom: () => 1 }),
}));
const mockUseGetNodeTemplates = vi.fn();
vi.mock("src/api/agent-playground/agent-playground", () => ({
  useGetNodeTemplates: (...args) => mockUseGetNodeTemplates(...args),
  useGetReferenceableGraphs: () => ({
    data: [],
    isLoading: false,
    isFetching: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));
vi.mock("../../store", () => ({
  useAgentPlaygroundStoreShallow: () => ({ currentAgent: { id: "agent-1" } }),
}));
vi.mock("../../components/NodeCard", () => ({
  default: ({ node }) => <span>{node.title}</span>,
}));

describe("palette", () => {
  it("lists served templates and the Agent entry flat, in palette order", () => {
    // The query's select turns templates into cards; feed that shape.
    const cards = templatesToPaletteCards(ALL_TEMPLATES);
    mockUseGetNodeTemplates.mockReturnValue({ data: cards, isLoading: false });
    render(<NodeSelectionPanel width={240} />);

    expect(mockUseGetNodeTemplates).toHaveBeenCalledWith({
      refetchOnMount: "always",
    });
    const text = document.body.textContent;
    const order = ["LLM Prompt", "Agent node", "If/Else", "HTTP request"];
    const positions = order.map((t) => text.indexOf(t));
    expect(positions.every((p) => p >= 0)).toBe(true);
    expect([...positions].sort((a, b) => a - b)).toEqual(positions);
    expect(screen.queryByText("Code")).toBeNull();
    // No category headers.
    expect(screen.queryByText("AI")).toBeNull();
    expect(screen.queryByText("Tools")).toBeNull();
  });

  it("filters the list by name or description from the search box", () => {
    const cards = templatesToPaletteCards(ALL_TEMPLATES);
    mockUseGetNodeTemplates.mockReturnValue({ data: cards, isLoading: false });
    render(<NodeSelectionPanel width={240} />);
    const search = screen.getByPlaceholderText("Search node");

    fireEvent.change(search, { target: { value: "route" } });
    expect(screen.getByText("If/Else")).toBeInTheDocument();
    expect(screen.queryByText("LLM Prompt")).toBeNull();
    expect(screen.queryByText("Agent node")).toBeNull();

    fireEvent.change(search, { target: { value: "agent" } });
    expect(screen.getByText("Agent node")).toBeInTheDocument();
    expect(screen.queryByText("If/Else")).toBeNull();

    fireEvent.change(search, { target: { value: "zzz" } });
    expect(screen.getByText("No nodes match")).toBeInTheDocument();
  });
});
