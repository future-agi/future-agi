import React from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import DownloadsView from "../DownloadsView";

const { getMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => getMock(...args) },
  endpoints: {
    project: {
      createBulkExport: "/tracer/bulk-exports/",
      bulkExportStatus: (jobId) =>
        `/tracer/bulk-exports/${encodeURIComponent(jobId)}/`,
    },
  },
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

const renderDownloads = (projectId = "project-1") =>
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/observe/:observeId/downloads"
        element={<DownloadsView />}
      />
    </Routes>,
    { route: `/dashboard/observe/${projectId}/downloads` },
  );

describe("DownloadsView", () => {
  beforeEach(() => {
    getMock.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("lists project exports and fetches a fresh signed URL on Download click", async () => {
    getMock.mockResolvedValueOnce({
      data: {
        jobs: [
          {
            id: "job-ready",
            row_type: "traces",
            format: "csv",
            compression: "gzip",
            status: "completed",
            row_count: 1250,
            created_at: "2026-12-27T10:00:00Z",
          },
          {
            id: "job-failed",
            row_type: "spans",
            format: "parquet",
            compression: "none",
            status: "failed",
            row_count: 0,
            error: "Export timed out. Please retry.",
            created_at: "2026-12-27T09:00:00Z",
          },
        ],
      },
    });
    getMock.mockResolvedValueOnce({
      data: {
        id: "job-ready",
        status: "completed",
        download_url: "https://downloads.example.test/fresh-signed.csv.gz",
      },
    });

    const clickedHrefs = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      function recordClick() {
        clickedHrefs.push(this.href);
      },
    );

    renderDownloads("project-1");

    expect(await screen.findByText("Traces")).toBeInTheDocument();
    expect(screen.getByText("CSV (.gz)")).toBeInTheDocument();
    expect(screen.getByText("Ready")).toBeInTheDocument();
    expect(screen.getByText("1,250")).toBeInTheDocument();
    expect(screen.getByText("Spans")).toBeInTheDocument();
    expect(
      screen.getByText("Export timed out. Please retry."),
    ).toBeInTheDocument();

    expect(getMock).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        params: { project_id: "project-1" },
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: /download/i }));

    await waitFor(() => {
      expect(getMock).toHaveBeenCalledWith("/tracer/bulk-exports/job-ready/");
    });
    expect(clickedHrefs).toEqual([
      "https://downloads.example.test/fresh-signed.csv.gz",
    ]);
  });

  it("renders an empty state when the project has no exports", async () => {
    getMock.mockResolvedValueOnce({ data: { jobs: [] } });

    renderDownloads("project-empty");

    expect(await screen.findByText("No exports yet")).toBeInTheDocument();
  });

  it("renders an error alert with Retry when loading exports fails", async () => {
    getMock
      .mockRejectedValueOnce(new Error("Network failure"))
      .mockResolvedValueOnce({ data: { jobs: [] } });

    renderDownloads("project-err");

    expect(await screen.findByText("Network failure")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(await screen.findByText("No exports yet")).toBeInTheDocument();
  });
});
