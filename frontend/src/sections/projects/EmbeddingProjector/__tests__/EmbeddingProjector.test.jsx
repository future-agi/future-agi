import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import EmbeddingProjector from "../EmbeddingProjector";
import { fetchProjection } from "../projectorApi";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../projectorApi", () => ({ fetchProjection: vi.fn() }));

const ready = {
  status: "ready",
  method: "pca",
  sample_size: 3,
  sample_limit: 5000,
  points: [
    {
      trace_id: "t-left",
      x: -0.8,
      y: -0.8,
      cluster_id: "S-1",
      has_issues: true,
      eval_score: 0.2,
    },
    {
      trace_id: "t-mid",
      x: -0.6,
      y: -0.5,
      cluster_id: "S-1",
      has_issues: true,
      eval_score: 0.3,
    },
    {
      trace_id: "t-right",
      x: 0.9,
      y: 0.9,
      cluster_id: null,
      has_issues: false,
      eval_score: null,
    },
  ],
};

const renderProjector = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <EmbeddingProjector
        projectId="proj-1"
        startDate="2026-11-01T00:00:00Z"
        endDate="2026-11-08T00:00:00Z"
      />
    </QueryClientProvider>,
  );

describe("EmbeddingProjector", () => {
  beforeEach(() => {
    fetchProjection.mockReset();
  });

  it("says the projection is being computed while pending", async () => {
    fetchProjection.mockResolvedValue({
      ...ready,
      status: "pending",
      points: [],
      sample_size: 0,
    });
    renderProjector();
    expect(
      await screen.findByText(/Computing the projection/),
    ).toBeInTheDocument();
    expect(fetchProjection).toHaveBeenCalledWith(
      "proj-1",
      "2026-11-01T00:00:00Z",
      "2026-11-08T00:00:00Z",
      expect.anything(),
    );
  });

  it("box-selecting points links to the trace list filtered to them", async () => {
    fetchProjection.mockResolvedValue(ready);
    renderProjector();
    const plot = await screen.findByRole("img", {
      name: /Embedding projection/,
    });
    expect(screen.getAllByTestId("projector-point")).toHaveLength(3);
    plot.getBoundingClientRect = () => ({
      left: 0,
      top: 0,
      width: 640,
      height: 400,
      right: 640,
      bottom: 400,
      x: 0,
      y: 0,
    });
    // Drag over the lower-left quarter of the plot (screen y grows downward).
    fireEvent.mouseDown(plot, { clientX: 0, clientY: 400 });
    fireEvent.mouseMove(plot, { clientX: 320, clientY: 200 });
    fireEvent.mouseUp(plot, { clientX: 320, clientY: 200 });

    expect(screen.getByText("2 traces selected")).toBeInTheDocument();
    const open = screen.getByRole("link", { name: /Show in traces/ });
    const url = new URL(open.getAttribute("href"), "http://x");
    const [filter] = JSON.parse(url.searchParams.get("observeLinkFilter"));
    expect(filter.column_id).toBe("trace_id");
    expect(filter.filter_config.filter_value.sort()).toEqual([
      "t-left",
      "t-mid",
    ]);
  });

  it("switches colouring to eval score", async () => {
    fetchProjection.mockResolvedValue(ready);
    renderProjector();
    await screen.findByRole("img", { name: /Embedding projection/ });
    expect(screen.getByText("S-1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Eval score" }));
    expect(screen.getByText("Score < 0.4")).toBeInTheDocument();
    expect(screen.getByText("No eval score")).toBeInTheDocument();
  });
});
