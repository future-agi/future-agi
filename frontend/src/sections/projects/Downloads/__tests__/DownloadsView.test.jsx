import React from "react";
import { Link, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import DownloadsView from "../DownloadsView";

const { getMock, postMock } = vi.hoisted(() => ({
  getMock: vi.fn(),
  postMock: vi.fn(),
}));

// `yarn contracts:check` compares the templates with the generated contract.
vi.mock("src/api/contracts/api-surface", () => ({
  apiPath: (template, params = {}) =>
    template.replace(/\{([^}]+)\}/g, (_, key) =>
      encodeURIComponent(params[key]),
    ),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => getMock(...args),
    post: (...args) => postMock(...args),
  },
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

const RUNNING_JOB = { ...READY_JOB, id: "job/1", status: "running" };
const FAILED_JOB = {
  ...READY_JOB,
  id: "job/1",
  status: "failed",
  error: "Export timed out. Please retry.",
};
const CANCELLED_JOB = { ...FAILED_JOB, error: "Cancelled by user." };

const listOf = (...jobs) => ({ data: { jobs } });

// A refusal in the API's error envelope: its message is under every key.
const refusal = (statusCode, code, message) => ({
  statusCode,
  status: false,
  code,
  detail: message,
  message,
  error: message,
  result: message,
});

// A request that stays open until the test answers it.
const pendingRequest = () => {
  let answer;
  const promise = new Promise((resolve) => {
    answer = resolve;
  });
  return { promise, answer };
};

const renderDownloads = (projectId = "project-1") =>
  renderWithRouter(
    <>
      <Link to="/dashboard/observe/project-2/downloads">Other project</Link>
      <Routes>
        <Route
          path="/dashboard/observe/:observeId/downloads"
          element={<DownloadsView />}
        />
      </Routes>
    </>,
    { route: `/dashboard/observe/${projectId}/downloads` },
  );

describe("DownloadsView", () => {
  beforeEach(() => {
    getMock.mockReset();
    postMock.mockReset();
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
        "The export could not be completed. Retry it, or start a new export.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Download" }),
    ).not.toBeInTheDocument();
  });

  it.each([
    ["queued", "Cancel"],
    ["running", "Cancel"],
    ["completed", "Download"],
    ["failed", "Retry"],
  ])("gives a %s export only the %s button", async (status, label) => {
    getMock.mockResolvedValueOnce(listOf({ ...READY_JOB, status }));

    renderDownloads();

    const table = await screen.findByRole("table", { name: "Project exports" });
    const buttons = within(table).getAllByRole("button");
    expect(buttons.map((button) => button.textContent)).toEqual([label]);
  });

  it("cancels an export and then offers to retry it", async () => {
    const request = pendingRequest();
    getMock
      .mockResolvedValueOnce(listOf(RUNNING_JOB))
      .mockResolvedValueOnce(listOf(CANCELLED_JOB));
    postMock.mockReturnValueOnce(request.promise);

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(postMock.mock.calls).toEqual([
      ["/tracer/bulk-exports/job%2F1/cancel/", {}],
    ]);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(getMock).toHaveBeenCalledTimes(1);

    await act(async () => request.answer({ data: CANCELLED_JOB }));

    expect(await screen.findByText("Cancelled by user.")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    });
    expect(
      screen.queryByRole("button", { name: "Cancel" }),
    ).not.toBeInTheDocument();
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("retries a failed export and lists the new one above it", async () => {
    const request = pendingRequest();
    const started = { ...READY_JOB, id: "job-2", status: "queued" };
    getMock
      .mockResolvedValueOnce(listOf(FAILED_JOB))
      .mockResolvedValueOnce(listOf(started, FAILED_JOB));
    postMock.mockReturnValueOnce(request.promise);

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));

    expect(postMock.mock.calls).toEqual([
      ["/tracer/bulk-exports/job%2F1/retry/", {}],
    ]);
    expect(screen.getByRole("button", { name: "Retry" })).toBeDisabled();

    await act(async () => request.answer({ data: started }));

    expect(await screen.findByText("Queued")).toBeInTheDocument();
    const [, first, second] = screen.getAllByRole("row");
    expect(
      within(first).getByRole("button", { name: "Cancel" }),
    ).toBeInTheDocument();
    expect(within(second).getByText("Failed")).toBeInTheDocument();
    expect(getMock).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("disables only the export that is being retried", async () => {
    getMock.mockResolvedValueOnce(
      listOf(FAILED_JOB, { ...FAILED_JOB, id: "job-2" }),
    );
    postMock.mockReturnValueOnce(pendingRequest().promise);

    renderDownloads();
    const [first, second] = await screen.findAllByRole("button", {
      name: "Retry",
    });
    fireEvent.click(first);

    expect(first).toBeDisabled();
    expect(second).toBeEnabled();
  });

  it.each([
    [
      "a cancel after the export finished",
      RUNNING_JOB,
      "Cancel",
      refusal(
        409,
        "export_not_cancellable",
        "Only a queued or running export can be cancelled.",
      ),
      "Only a queued or running export can be cancelled.",
    ],
    [
      "a retry while the same export runs",
      FAILED_JOB,
      "Retry",
      refusal(
        409,
        "export_in_progress",
        "The same export is already queued or running.",
      ),
      "The same export is already queued or running.",
    ],
    [
      "a retry over the export limit",
      FAILED_JOB,
      "Retry",
      refusal(
        429,
        "export_limit",
        "This project already has the most exports running at once. Wait for one to finish.",
      ),
      "This project already has the most exports running at once. Wait for one to finish.",
    ],
    [
      "a refusal without a message",
      FAILED_JOB,
      "Retry",
      { statusCode: 409 },
      "This export could not be retried. Start a new export instead.",
    ],
    [
      "an export that is gone",
      FAILED_JOB,
      "Retry",
      NOT_FOUND,
      "This export is no longer available. Start a new export to download these rows.",
    ],
    [
      "a server error on Retry",
      FAILED_JOB,
      "Retry",
      refusal(500, "server_error", "Internal detail"),
      "Could not retry this export. Try again in a moment.",
    ],
    [
      "a lost connection on Cancel",
      RUNNING_JOB,
      "Cancel",
      { message: "Network Error", transportCode: "ERR_NETWORK" },
      "Could not cancel this export. Try again in a moment.",
    ],
  ])(
    "explains %s and reads the list again",
    async (_name, job, label, failure, message) => {
      getMock
        .mockResolvedValueOnce(listOf(job))
        .mockResolvedValueOnce(listOf(READY_JOB));
      postMock.mockRejectedValueOnce(failure);

      renderDownloads();
      fireEvent.click(await screen.findByRole("button", { name: label }));

      expect(await screen.findByRole("alert")).toHaveTextContent(message);
      expect(
        await screen.findByRole("button", { name: "Download" }),
      ).toBeEnabled();
      expect(screen.getByRole("alert")).toHaveTextContent(message);
      expect(getMock).toHaveBeenCalledTimes(2);
    },
  );

  it("can be pressed again after the export limit refused it", async () => {
    getMock.mockResolvedValue(listOf(FAILED_JOB));
    postMock
      .mockRejectedValueOnce(refusal(429, "export_limit", "Wait for one."))
      .mockResolvedValueOnce({ data: { ...READY_JOB, status: "queued" } });

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Wait for one.");
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));

    expect(postMock).toHaveBeenCalledTimes(2);
    await waitFor(() => {
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });
  });

  it("keeps a late answer out of another project's list", async () => {
    const request = pendingRequest();
    getMock
      .mockResolvedValueOnce(listOf(FAILED_JOB))
      .mockResolvedValueOnce(listOf(READY_JOB));
    postMock.mockReturnValueOnce(request.promise);

    renderDownloads();
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    fireEvent.click(screen.getByRole("link", { name: "Other project" }));
    expect(
      await screen.findByRole("button", { name: "Download" }),
    ).toBeInTheDocument();

    await act(async () => request.answer({ data: FAILED_JOB }));

    expect(getMock).toHaveBeenCalledTimes(2);
    expect(getMock).toHaveBeenLastCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({ params: { project_id: "project-2" } }),
    );
    expect(
      screen.getByRole("button", { name: "Download" }),
    ).toBeInTheDocument();
  });
});
