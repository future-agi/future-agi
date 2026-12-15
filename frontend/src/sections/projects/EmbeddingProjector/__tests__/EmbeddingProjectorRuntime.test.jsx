import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import EmbeddingProjector from "../EmbeddingProjector";
import { fetchProjection } from "../projectorApi";
import {
  CLUSTER_PALETTE,
  ISSUE_COLOR,
  MAX_POLLS,
  pollsExhausted,
  POLL_MS,
  projectionPollInterval,
} from "../projectorModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../projectorApi", () => ({ fetchProjection: vi.fn() }));

const point = (id, x, y) => ({
  trace_id: id,
  x,
  y,
  cluster_id: "S-1",
  has_issues: true,
  eval_score: 0.5,
});

const ready = {
  status: "ready",
  stale: false,
  method: "pca",
  sample_size: 2,
  sample_limit: 5000,
  points: [point("t-a", -0.5, -0.5), point("t-b", 0.5, 0.5)],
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

const pollQuery = (status, dataUpdateCount = 1) => ({
  state: { data: { status }, dataUpdateCount },
});

describe("projectionPollInterval", () => {
  it("polls while pending, up to a cap", () => {
    expect(projectionPollInterval(pollQuery("pending"))).toBe(POLL_MS);
    expect(projectionPollInterval(pollQuery("pending", MAX_POLLS))).toBe(false);
  });

  it("stops polling once the projection is ready or failed", () => {
    expect(projectionPollInterval(pollQuery("ready"))).toBe(false);
    expect(projectionPollInterval(pollQuery("failed"))).toBe(false);
  });

  it("does not poll a busy project, which has no build queued", () => {
    expect(projectionPollInterval(pollQuery("busy"))).toBe(false);
  });

  it("does not poll a result served while a rebuild is not running", () => {
    const query = {
      state: { data: { status: "ready", stale: false }, dataUpdateCount: 2 },
    };
    expect(projectionPollInterval(query)).toBe(false);
  });

  it("keeps polling while a stale projection is being rebuilt", () => {
    const query = {
      state: { data: { status: "ready", stale: true }, dataUpdateCount: 2 },
    };
    expect(projectionPollInterval(query)).toBe(POLL_MS);
  });
});

describe("pollsExhausted", () => {
  it("is true once a pending or stale result has used every poll", () => {
    expect(pollsExhausted({ status: "pending" }, MAX_POLLS)).toBe(true);
    expect(pollsExhausted({ status: "ready", stale: true }, MAX_POLLS)).toBe(
      true,
    );
  });

  it("is false while polls remain or nothing is being waited on", () => {
    expect(pollsExhausted({ status: "pending" }, MAX_POLLS - 1)).toBe(false);
    expect(pollsExhausted({ status: "ready", stale: false }, MAX_POLLS)).toBe(
      false,
    );
    expect(pollsExhausted({ status: "busy" }, MAX_POLLS)).toBe(false);
  });
});

describe("cluster palette", () => {
  it("never gives a cluster the colour of unclustered traces with issues", () => {
    expect(CLUSTER_PALETTE).not.toContain(ISSUE_COLOR);
    expect(new Set(CLUSTER_PALETTE).size).toBe(CLUSTER_PALETTE.length);
  });
});

describe("EmbeddingProjector states", () => {
  beforeEach(() => {
    fetchProjection.mockReset();
  });

  it("shows an error state when the build failed", async () => {
    fetchProjection.mockResolvedValue({
      ...ready,
      status: "failed",
      points: [],
      sample_size: 0,
    });
    renderProjector();
    expect(
      await screen.findByText(/The projection could not be built/),
    ).toBeInTheDocument();
  });

  it("says so when the project is busy with other projections", async () => {
    fetchProjection.mockResolvedValue({
      ...ready,
      status: "busy",
      points: [],
      sample_size: 0,
    });
    renderProjector();
    expect(
      await screen.findByText(/still being computed for this project/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Computing the projection/)).toBeNull();
  });

  it("does not claim an update is running once the projection is not stale", async () => {
    fetchProjection.mockResolvedValue({ ...ready, stale: false });
    renderProjector();
    await screen.findAllByTestId("projector-point");
    expect(screen.queryByText(/Updating with new traces/)).toBeNull();
  });

  it("says a shown projection is being updated when it is stale", async () => {
    fetchProjection.mockResolvedValue({ ...ready, stale: true });
    renderProjector();
    expect(await screen.findByText(/Updating with new traces/)).toBeVisible();
    expect(screen.getAllByTestId("projector-point")).toHaveLength(2);
  });

  it("states what it projects", async () => {
    fetchProjection.mockResolvedValue(ready);
    renderProjector();
    expect(
      await screen.findByText(/root input embeddings of sampled traces/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/PCA/)).toBeInTheDocument();
  });

  it("drops the drag box when the mouse leaves the plot", async () => {
    fetchProjection.mockResolvedValue(ready);
    renderProjector();
    const plot = await screen.findByRole("img", {
      name: /Embedding projection/,
    });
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
    fireEvent.mouseDown(plot, { clientX: 0, clientY: 400 });
    fireEvent.mouseMove(plot, { clientX: 320, clientY: 200 });
    expect(plot.querySelector("rect")).not.toBeNull();
    fireEvent.mouseLeave(plot);
    expect(plot.querySelector("rect")).toBeNull();
    fireEvent.mouseMove(plot, { clientX: 400, clientY: 100 });
    expect(plot.querySelector("rect")).toBeNull();
  });
});
