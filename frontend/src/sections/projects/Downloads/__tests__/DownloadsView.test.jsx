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

const READY_JOB = {
  id: "job-ready",
  row_type: "traces",
  format: "csv",
  compression: "none",
  status: "completed",
  row_count: 3,
  created_at: "2026-12-27T10:00:00Z",
};

// The axios interceptor rejects with the error body and its `statusCode`.
const NOT_FOUND = {
  statusCode: 404,
  code: "not_found",
  message: "No BulkExportJob matches the given query.",
};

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

    expect(
      await screen.findByText(
        "Could not load your exports. Try again in a moment.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Network failure")).not.toBeInTheDocument();
    expect(screen.queryByText("No exports yet")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(await screen.findByText("No exports yet")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says the project is not available when the list answers 404", async () => {
    getMock.mockRejectedValueOnce(NOT_FOUND);

    renderDownloads("project-missing");

    expect(
      await screen.findByText(
        "This project does not exist, or you do not have access to it.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("No exports yet")).not.toBeInTheDocument();
  });

  it("explains a 404 on Download and reads the list again", async () => {
    getMock
      .mockResolvedValueOnce({ data: { jobs: [READY_JOB] } })
      .mockRejectedValueOnce(NOT_FOUND)
      .mockResolvedValueOnce({ data: { jobs: [] } });

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Download" }));

    expect(
      await screen.findByText(/This export is no longer available\./),
    ).toBeInTheDocument();
    expect(await screen.findByText("No exports yet")).toBeInTheDocument();
    expect(screen.queryByText(NOT_FOUND.message)).not.toBeInTheDocument();
    expect(getMock).toHaveBeenCalledTimes(3);
  });

  it.each([
    [
      "the reason from the server",
      "Create a new private export to download this job.",
      "Create a new private export to download this job.",
    ],
    [
      "that the file is not available",
      "",
      "The file for this export has expired or is not available. Start a new export to download these rows.",
    ],
  ])("shows %s when there is no link", async (_name, error, message) => {
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    getMock
      .mockResolvedValueOnce({ data: { jobs: [READY_JOB] } })
      .mockResolvedValueOnce({
        data: { ...READY_JOB, download_url: null, error },
      });

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Download" }));

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(click).not.toHaveBeenCalled();
  });

  it("offers another try when the link request fails on the server", async () => {
    getMock
      .mockResolvedValueOnce({ data: { jobs: [READY_JOB] } })
      .mockRejectedValueOnce({ statusCode: 500, message: { code: "E1" } });

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Download" }));

    expect(
      await screen.findByText(
        "Could not get the download link. Try again in a moment.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Download" })).toBeEnabled();
  });

  it("explains a failed export that has no stored reason", async () => {
    getMock.mockResolvedValueOnce({
      data: { jobs: [{ ...READY_JOB, status: "failed", error: "" }] },
    });

    renderDownloads();

    expect(await screen.findByText("Failed")).toBeInTheDocument();
    expect(
      screen.getByText(
        "The export could not be completed. Start a new export to try again.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Download" }),
    ).not.toBeInTheDocument();
  });
});
