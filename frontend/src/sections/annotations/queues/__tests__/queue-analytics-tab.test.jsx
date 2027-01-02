import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import QueueAnalyticsTab from "../view/queue-analytics-tab";

const {
  mockAxiosGet,
  mockCreateObjectURL,
  mockRevokeObjectURL,
  mockUseQueueAnalytics,
  mockEnqueueSnackbar,
  mockWaitForExportJob,
  mockDownloadStoredExport,
  mockUseDatasetRuns,
} = vi.hoisted(() => ({
  mockUseDatasetRuns: vi.fn(),
  mockAxiosGet: vi.fn(),
  mockCreateObjectURL: vi.fn(),
  mockRevokeObjectURL: vi.fn(),
  mockUseQueueAnalytics: vi.fn(),
  mockEnqueueSnackbar: vi.fn(),
  mockWaitForExportJob: vi.fn(),
  mockDownloadStoredExport: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  annotationQueueEndpoints: {
    export: (queueId) => `/model-hub/annotation-queues/${queueId}/export/`,
    exportJob: (queueId, jobId) =>
      `/model-hub/annotation-queues/${queueId}/export-jobs/${jobId}/`,
  },
  useQueueAnalytics: mockUseQueueAnalytics,
  waitForExportJob: mockWaitForExportJob,
  downloadStoredExport: mockDownloadStoredExport,
}));

vi.mock("src/api/develop/runs", () => ({ useDatasetRuns: mockUseDatasetRuns }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mockAxiosGet,
  },
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: mockEnqueueSnackbar,
}));

describe("QueueAnalyticsTab", () => {
  beforeEach(() => {
    mockAxiosGet.mockReset();
    mockCreateObjectURL.mockReset();
    mockRevokeObjectURL.mockReset();
    mockEnqueueSnackbar.mockReset();
    mockWaitForExportJob.mockReset();
    mockDownloadStoredExport.mockReset();
    mockUseDatasetRuns.mockReset().mockReturnValue({ data: undefined });
    mockCreateObjectURL.mockReturnValue("blob:queue-export");
    Object.defineProperty(URL, "createObjectURL", {
      configurable: true,
      value: mockCreateObjectURL,
    });
    Object.defineProperty(URL, "revokeObjectURL", {
      configurable: true,
      value: mockRevokeObjectURL,
    });
  });

  it("renders in-progress and pending-review items as separate buckets", () => {
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 6,
        status_breakdown: {
          pending: 1,
          in_progress: 1,
          in_review: 1,
          needs_changes: 1,
          resubmitted: 1,
          completed: 1,
          skipped: 0,
        },
        throughput: { avg_per_day: 0, daily: [] },
        annotator_performance: [],
        label_distribution: {},
      },
    });

    render(<QueueAnalyticsTab queueId="queue-1" />);

    expect(screen.getByText("In Progress: 1")).toBeInTheDocument();
    expect(screen.getByText("In Review: 1")).toBeInTheDocument();
    expect(screen.getByText("Needs Changes: 1")).toBeInTheDocument();
    expect(screen.getByText("Resubmitted: 1")).toBeInTheDocument();
    expect(screen.getByText("Pending Annotation: 1")).toBeInTheDocument();
  });

  it("formats JSON label distribution keys containing quotes, null, boolean, and empty text", () => {
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 5,
        status_breakdown: { completed: 5 },
        throughput: { avg_per_day: 1, daily: [] },
        annotator_performance: [],
        label_distribution: {
          "label-text": {
            name: "Notes",
            type: "text",
            values: {
              [JSON.stringify({ text: "it's fine" })]: 2,
              [JSON.stringify({ text: 'He said "hi"' })]: 1,
              [JSON.stringify({ text: "" })]: 1,
            },
          },
          "label-cat": {
            name: "Category",
            type: "categorical",
            values: {
              [JSON.stringify({ selected: ["Don't know"] })]: 3,
            },
          },
          "label-thumbs": {
            name: "Helpful",
            type: "thumbs",
            values: {
              [JSON.stringify({ value: null })]: 1,
              [JSON.stringify({ value: true })]: 1,
            },
          },
        },
      },
    });

    render(<QueueAnalyticsTab queueId="queue-1" />);

    expect(screen.getByText("it's fine")).toBeInTheDocument();
    expect(screen.getByText('He said "hi"')).toBeInTheDocument();
    expect(screen.getByText("Don't know")).toBeInTheDocument();
    expect(screen.getByText("true")).toBeInTheDocument();
    expect(screen.getAllByText("—")).toHaveLength(2);
    expect(screen.queryByText(/\{/)).not.toBeInTheDocument();
  });

  it("renders completed analytics as item counts, not label score counts", () => {
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 10,
        status_breakdown: {
          pending: 6,
          in_review: 0,
          needs_changes: 0,
          resubmitted: 0,
          completed: 4,
          skipped: 0,
        },
        throughput: { avg_per_day: 0.1, total_completed: 4, daily: [] },
        annotator_performance: [
          {
            user_id: "user-1",
            name: "Kartik",
            completed: 4,
            last_active: null,
          },
        ],
        label_distribution: {},
      },
    });

    render(<QueueAnalyticsTab queueId="queue-1" />);

    expect(screen.getByText("40%")).toBeInTheDocument();
    expect(screen.getByText("Completed: 4")).toBeInTheDocument();
    const performanceRow = screen.getByRole("row", {
      name: /Kartik\s+4/i,
    });
    expect(within(performanceRow).getByText("4")).toBeInTheDocument();
  });

  describe("the answers of an experiment's pairwise review", () => {
    // `review` as test_the_queue_list_names_the_reviewed_runs_and_rows_are_added_to_it
    // (model_hub/tests/test_experiment_review_items.py) reads it from the queue.
    const review = {
      kind: "experiment_review",
      mode: "pairwise",
      dataset_id: "dataset-1",
      run_id: "run-plain",
      run_a: "run-plain",
      run_b: "run-loud",
      blind: true,
    };
    // `label_distribution` as test_the_analytics_mark_the_preference_label, there.
    const answers = (more = {}) =>
      mockUseQueueAnalytics.mockReturnValue({
        isLoading: false,
        data: {
          total: 5,
          status_breakdown: { completed: 5 },
          throughput: { avg_per_day: 0, daily: [] },
          annotator_performance: [],
          label_distribution: {
            "label-1": {
              name: "Overall preference",
              type: "categorical",
              kind: "pairwise",
              values: {
                [JSON.stringify({ selected: ["A"] })]: 3,
                [JSON.stringify({ selected: ["B"] })]: 1,
                [JSON.stringify({ selected: ["Tie"] })]: 1,
              },
            },
            ...more,
          },
        },
      });

    it("are counted under the name of the run", () => {
      answers();
      mockUseDatasetRuns.mockReturnValue({
        data: {
          results: [
            { run_id: "run-loud", label: "#3", name: "Loud bot" },
            { run_id: "run-plain", label: "#12", name: "Plain bot" },
          ],
        },
      });
      render(<QueueAnalyticsTab queueId="queue-1" review={review} isManager />);

      expect(mockUseDatasetRuns).toHaveBeenCalledWith("dataset-1", {
        enabled: true,
      });
      const count = (name) =>
        screen.getByText(name).parentElement.lastElementChild.textContent;
      expect(count("#12 Plain bot")).toBe("3");
      expect(count("#3 Loud bot")).toBe("1");
      expect(count("Tie")).toBe("1");
      expect(screen.queryByText("A")).not.toBeInTheDocument();
    });

    it("do not name the runs to a blind reviewer", () => {
      answers();
      render(<QueueAnalyticsTab queueId="queue-1" review={review} />);
      expect(mockUseDatasetRuns).toHaveBeenLastCalledWith("dataset-1", {
        enabled: false,
      });
      expect(screen.getByText("Run 1")).toBeInTheDocument();
      expect(screen.getByText("Run 2")).toBeInTheDocument();
      // The page letters a blind review by place, so A would mislead here.
      expect(screen.queryByText("A")).not.toBeInTheDocument();
    });

    it("leave the A of another label of the queue alone", () => {
      answers({
        "label-2": {
          name: "Grade",
          type: "categorical",
          kind: null,
          values: { [JSON.stringify({ selected: ["A"] })]: 2 },
        },
      });
      render(<QueueAnalyticsTab queueId="queue-1" review={review} isManager />);
      expect(screen.getAllByText("Run 1")).toHaveLength(1);
      expect(
        screen.getByText("A").parentElement.lastElementChild,
      ).toHaveTextContent("2");
    });

    it("keep the letter when the runs cannot be read, and in any other queue", () => {
      answers();
      const { unmount } = render(
        <QueueAnalyticsTab
          queueId="queue-1"
          review={{ ...review, blind: false }}
        />,
      );
      expect(screen.getByText("A")).toBeInTheDocument();
      unmount();

      render(<QueueAnalyticsTab queueId="queue-1" review={null} />);
      expect(screen.getByText("A")).toBeInTheDocument();
      expect(mockUseDatasetRuns).toHaveBeenLastCalledWith(undefined, {
        enabled: false,
      });
    });
  });

  it("downloads CSV exports from the backend export endpoint", async () => {
    const user = userEvent.setup();
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 1,
        status_breakdown: {
          pending: 0,
          in_review: 0,
          needs_changes: 0,
          resubmitted: 0,
          completed: 1,
          skipped: 0,
        },
        throughput: { avg_per_day: 1, total_completed: 1, daily: [] },
        annotator_performance: [],
        label_distribution: {},
      },
    });
    mockAxiosGet.mockResolvedValue({
      data: 'item_id,review_status,value\nitem-1,approved,"{""value"":""up""}"',
    });

    render(<QueueAnalyticsTab queueId="queue-1" />);

    await user.click(screen.getByRole("button", { name: /export csv/i }));

    await waitFor(() => {
      expect(mockAxiosGet).toHaveBeenCalledWith(
        "/model-hub/annotation-queues/queue-1/export/",
        { params: { export_format: "csv" }, responseType: "blob" },
      );
    });
    expect(mockCreateObjectURL).toHaveBeenCalled();
    expect(mockRevokeObjectURL).toHaveBeenCalledWith("blob:queue-export");
  });

  it("surfaces the backend 413 cap message instead of the generic failure", async () => {
    const user = userEvent.setup();
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 1,
        status_breakdown: {
          pending: 0,
          in_review: 0,
          needs_changes: 0,
          resubmitted: 0,
          completed: 1,
          skipped: 0,
        },
        throughput: { avg_per_day: 1, total_completed: 1, daily: [] },
        annotator_performance: [],
        label_distribution: {},
      },
    });
    // The export uses responseType:"blob", so the 413 body arrives as a Blob —
    // the handler must read and parse it to surface the server's cap message.
    const capMessage =
      "This export has 5,000 rows, over the 2,000-row cap. Narrow the queue.";
    const payload = JSON.stringify({
      result: capMessage,
      code: "export_too_large",
    });
    const errorBody = new Blob([payload], { type: "application/json" });
    // jsdom's Blob has no `.text()` (real browsers do); stub it so the Blob
    // still passes `instanceof Blob` and reads back the browser way.
    errorBody.text = async () => payload;
    mockAxiosGet.mockRejectedValue({
      response: { status: 413, data: errorBody },
    });

    render(<QueueAnalyticsTab queueId="queue-1" />);

    await user.click(screen.getByRole("button", { name: /export csv/i }));

    // Reverting the Blob-parsing branch to a bare `enqueueSnackbar("Export
    // failed")` would surface the generic string and fail this assertion.
    await waitFor(() => {
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(capMessage, {
        variant: "error",
      });
    });
    expect(mockCreateObjectURL).not.toHaveBeenCalled();
  });

  it("shows the background job's failure reason", async () => {
    const user = userEvent.setup();
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 1001,
        status_breakdown: {},
        throughput: {},
        annotator_performance: [],
        label_distribution: {},
      },
    });
    const payload = JSON.stringify({
      job_id: "failed-job",
      message: "We're preparing the file.",
    });
    const scheduled = new Blob([payload]);
    scheduled.text = async () => payload;
    mockAxiosGet.mockResolvedValue({ status: 202, data: scheduled });
    mockWaitForExportJob.mockRejectedValue(
      new Error("Export storage is unavailable"),
    );
    render(<QueueAnalyticsTab queueId="queue-1" />);
    await user.click(screen.getByRole("button", { name: /export csv/i }));
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Export storage is unavailable",
        { variant: "error" },
      ),
    );
    expect(mockDownloadStoredExport).not.toHaveBeenCalled();
  });

  it.each([
    [
      "nested result envelope",
      { result: { job_id: "job-9", message: "Preparing" } },
    ],
    ["missing job id", { message: "Preparing" }],
    ["blank job id", { job_id: " ", message: "Preparing" }],
    ["non-string job id", { job_id: 9, message: "Preparing" }],
    ["missing message", { job_id: "job-9" }],
    ["blank message", { job_id: "job-9", message: " " }],
    ["non-string message", { job_id: "job-9", message: {} }],
    ["null body", null],
  ])("rejects a malformed 202: %s", async (_name, body) => {
    const user = userEvent.setup();
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 1001,
        status_breakdown: {},
        throughput: {},
        annotator_performance: [],
        label_distribution: {},
      },
    });
    const payload = JSON.stringify(body);
    const scheduled = new Blob([payload]);
    scheduled.text = async () => payload;
    mockAxiosGet.mockResolvedValue({ status: 202, data: scheduled });

    render(<QueueAnalyticsTab queueId="queue-1" />);
    await user.click(screen.getByRole("button", { name: /export csv/i }));

    await waitFor(() => {
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Invalid export scheduling response. Please try again.",
        { variant: "error" },
      );
    });
    expect(mockWaitForExportJob).not.toHaveBeenCalled();
    expect(mockDownloadStoredExport).not.toHaveBeenCalled();
    expect(mockCreateObjectURL).not.toHaveBeenCalled();
    expect(mockEnqueueSnackbar).not.toHaveBeenCalledWith(expect.anything(), {
      variant: "info",
    });
  });

  it("waits for the background job and hands over the stored file on 202", async () => {
    const user = userEvent.setup();
    mockUseQueueAnalytics.mockReturnValue({
      isLoading: false,
      data: {
        total: 5000,
        status_breakdown: {
          pending: 0,
          in_review: 0,
          needs_changes: 0,
          resubmitted: 0,
          completed: 5000,
          skipped: 0,
        },
        throughput: { avg_per_day: 1, total_completed: 5000, daily: [] },
        annotator_performance: [],
        label_distribution: {},
      },
    });

    // The request asks for responseType:"blob", so the 202 body arrives as a
    // Blob and has to be read before it can be told apart from a real export.
    const scheduled = new Blob([
      JSON.stringify({
        job_id: "job-9",
        message: "We're preparing the file.",
      }),
    ]);
    scheduled.text = async () =>
      JSON.stringify({
        job_id: "job-9",
        message: "We're preparing the file.",
      });
    mockAxiosGet.mockResolvedValue({ status: 202, data: scheduled });
    mockWaitForExportJob.mockResolvedValue({
      status: "succeeded",
      file_url:
        "/model-hub/annotation-queues/queue-1/export-jobs/job-9/download/?token=signed",
      file_name: "queue_1_annotations.csv",
    });

    render(<QueueAnalyticsTab queueId="queue-1" />);

    await user.click(screen.getByRole("button", { name: /export csv/i }));

    await waitFor(() => {
      expect(mockDownloadStoredExport).toHaveBeenCalledWith(
        expect.objectContaining({ get: mockAxiosGet }),
        expect.objectContaining({
          file_url:
            "/model-hub/annotation-queues/queue-1/export-jobs/job-9/download/?token=signed",
          file_name: "queue_1_annotations.csv",
        }),
        "queue-export.csv",
      );
    });
    expect(mockWaitForExportJob.mock.calls[0][2]).toBe("job-9");
    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      "We're preparing the file.",
      {
        variant: "info",
      },
    );
    // The scheduling JSON must never be saved as though it were the export —
    // that is what a plain blob download would do with a 202.
    expect(mockCreateObjectURL).not.toHaveBeenCalled();
  });
});
