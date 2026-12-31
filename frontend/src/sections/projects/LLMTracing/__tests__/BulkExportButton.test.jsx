import { afterEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import BulkExportButton from "../BulkExportButton";
import {
  ATTRIBUTE_KEY_BUDGET_MESSAGE,
  getRequestedTraceAttributeKeys,
} from "../traceAttributeRequest";

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post, get },
}));

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  post.mockReset();
  get.mockReset();
});

const expiredUrl =
  "https://downloads.example.test/export.csv?signature=expired";
const freshUrl = "https://downloads.example.test/export.csv?signature=fresh";

async function completeExportAndExpireLink(jobId = "job") {
  vi.useFakeTimers();
  post.mockResolvedValueOnce({ data: { id: jobId, status: "queued" } });
  get.mockResolvedValueOnce({
    data: { id: jobId, status: "completed", download_url: expiredUrl },
  });
  render(
    <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
  );
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
  });
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1500);
  });
  expect(screen.getByText("Download export")).toBeInTheDocument();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(16 * 60 * 1000);
  });
  expect(get).toHaveBeenCalledTimes(1);
}

describe("BulkExportButton signed downloads", () => {
  it("encodes the job id for both polling and refreshed downloads", async () => {
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    const jobId = "job /?#";
    const statusPath = "/tracer/bulk-exports/job%20%2F%3F%23/";
    await completeExportAndExpireLink(jobId);
    expect(get).toHaveBeenNthCalledWith(1, statusPath);
    get.mockResolvedValueOnce({
      data: { id: jobId, status: "completed", download_url: freshUrl },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Download export" }));
    });
    expect(get).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenNthCalledWith(2, statusPath);
    expect(click).toHaveBeenCalledTimes(1);
    expect(click.mock.instances[0].href).toBe(freshUrl);
  });

  it("fetches and opens a fresh signed URL after the first link expires", async () => {
    const downloads = [];
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function download() {
        downloads.push(this.href);
      });
    await completeExportAndExpireLink();
    let resolveStatus;
    get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveStatus = resolve;
        }),
    );
    await act(async () => {
      fireEvent.click(screen.getByText("Download export"));
    });
    expect(get).toHaveBeenCalledTimes(2);
    expect(get).toHaveBeenLastCalledWith("/tracer/bulk-exports/job/");
    expect(click).not.toHaveBeenCalled();
    await act(async () => {
      resolveStatus({
        data: { id: "job", status: "completed", download_url: freshUrl },
      });
    });
    expect(click).toHaveBeenCalledTimes(1);
    expect(downloads).toEqual([freshUrl]);
  });

  it.each(["request fails", "URL unavailable"])(
    "does not open the stale URL when %s",
    async (failure) => {
      const click = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => {});
      await completeExportAndExpireLink();
      if (failure === "request fails")
        get.mockRejectedValueOnce(new Error("unavailable"));
      else
        get.mockResolvedValueOnce({
          data: { id: "job", status: "completed", download_url: null },
        });
      await act(async () => {
        fireEvent.click(screen.getByText("Download export"));
      });
      expect(get).toHaveBeenCalledTimes(2);
      expect(click).not.toHaveBeenCalled();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Could not download export. Please retry.",
      );
    },
  );
});

describe("BulkExportButton projection", () => {
  it("sends the displayed trace attributes, including keys with commas", async () => {
    post.mockResolvedValue({ data: { id: "job", status: "failed" } });
    const keys = getRequestedTraceAttributeKeys([
      { id: "trace_name", groupBy: "System" },
      { id: "metadata.path,with-comma", groupBy: "Custom Columns" },
      { id: "hidden", groupBy: "Custom Columns", isVisible: false },
    ]);
    render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={keys}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/tracer/bulk-exports/", {
        project_id: "project",
        row_type: "traces",
        format: "csv",
        filters: { filters: [], attribute_keys: ["metadata.path,with-comma"] },
      }),
    );
  });

  it("shows the custom-columns budget message when export creation returns attribute_keys_over_budget", async () => {
    post.mockRejectedValueOnce({
      response: {
        status: 400,
        data: {
          code: "attribute_keys_over_budget",
          message: "Request at most 100 attribute keys (512 chars each).",
        },
      },
    });
    render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["k1"]}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(
      await screen.findByText(ATTRIBUTE_KEY_BUDGET_MESSAGE),
    ).toBeInTheDocument();
  });

  it("includes topic in export filters for traces and omits it for spans", async () => {
    post.mockResolvedValue({ data: { id: "job", status: "failed" } });
    const topic = "intent:11111111-1111-4111-8111-111111111111";
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        topic={topic}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/tracer/bulk-exports/", {
        project_id: "project",
        row_type: "traces",
        format: "csv",
        filters: { filters: [], attribute_keys: [], topic },
      }),
    );

    post.mockClear();
    rerender(
      <BulkExportButton
        projectId="project"
        rowType="spans"
        filters={[]}
        topic={topic}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/tracer/bulk-exports/", {
        project_id: "project",
        row_type: "spans",
        format: "csv",
        filters: { filters: [] },
      }),
    );
  });
});

describe("stale export fields", () => {
  const fullColumns = [
    { id: "trace_id", name: "Trace Id" },
    { id: "customer.tier", name: "customer.tier" },
  ];
  const baseColumns = [{ id: "trace_id", name: "Trace Id" }];

  async function pickFields(labels, catalog = fullColumns) {
    get.mockResolvedValueOnce({ data: { fields: catalog } });
    fireEvent.click(screen.getByRole("button", { name: "Export options" }));
    await screen.findByLabelText(labels[0]);
    fireEvent.click(screen.getByLabelText("Select all fields"));
    for (const label of labels) {
      fireEvent.click(screen.getByLabelText(label));
    }
    fireEvent.click(screen.getByRole("button", { name: "Apply options" }));
  }

  it("drops fields removed when a custom attribute column is hidden and notifies", async () => {
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockResolvedValueOnce({ data: { fields: baseColumns } });
    post.mockResolvedValueOnce({ data: { id: "job", status: "failed" } });

    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    expect(get).toHaveBeenCalledWith("/tracer/bulk-exports/", {
      params: {
        project_id: "project",
        row_type: "traces",
        filters: JSON.stringify({ filters: [], attribute_keys: [] }),
      },
    });
    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_id"],
        filters: { filters: [], attribute_keys: [] },
      }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Fields no longer in this view were left out of the export.",
    );
  });

  it("skips catalog revalidation when filters and attributeKeys are unchanged", async () => {
    render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    post.mockResolvedValueOnce({ data: { id: "job", status: "failed" } });
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    expect(get).not.toHaveBeenCalled();
    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_id", "customer.tier"],
      }),
    );
  });

  it("drops fields removed when a SPAN_ATTRIBUTE filter is cleared", async () => {
    const spanAttrFilters = [
      {
        column_id: "customer.tier",
        filter_config: {
          col_type: "SPAN_ATTRIBUTE",
          filter_type: "text",
          filter_op: "equals",
          filter_value: "gold",
        },
      },
    ];
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={spanAttrFilters}
        attributeKeys={[]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockResolvedValueOnce({ data: { fields: baseColumns } });
    post.mockResolvedValueOnce({ data: { id: "job", status: "failed" } });

    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_id"],
      }),
    );
  });

  it("blocks export without posting when no picked fields remain in the view", async () => {
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockResolvedValue({ data: { fields: baseColumns } });

    const exportBtn = screen.getByRole("button", { name: "Export all rows" });
    fireEvent.click(exportBtn);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "None of the picked fields are in this view any more. Open Export options and pick fields again.",
    );
    expect(exportBtn).toBeEnabled();

    fireEvent.click(exportBtn);
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    expect(post).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "None of the picked fields are in this view any more. Open Export options and pick fields again.",
    );
    expect(exportBtn).toBeEnabled();
  });

  it("recovers cleanly and shows the fallback alert when catalog revalidation fails", async () => {
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockRejectedValueOnce(new Error("network"));

    const exportBtn = screen.getByRole("button", { name: "Export all rows" });
    fireEvent.click(exportBtn);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Export could not be queued. Please retry.",
    );
    expect(post).not.toHaveBeenCalled();
    expect(exportBtn).toBeEnabled();
  });

  it("shows the server 400 detail message when creating the export fails", async () => {
    post.mockRejectedValueOnce({
      status: false,
      code: "invalid",
      detail: "fields: Unknown export field: x",
      message: "fields: Unknown export field: x",
      error: "fields: Unknown export field: x",
      result: "fields: Unknown export field: x",
      attr: "fields",
      details: { fields: ["Unknown export field: x"] },
      statusCode: 400,
    });
    render(
      <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Export could not be queued: fields: Unknown export field: x",
    );
  });

  it("shows the server's cap message when too many exports are running", async () => {
    const capMessage =
      "This project already has the most exports running at once. Wait for one to finish.";
    post.mockRejectedValueOnce({
      status: false,
      type: "rate_limit",
      code: "export_limit",
      detail: capMessage,
      message: capMessage,
      error: capMessage,
      result: capMessage,
      statusCode: 429,
    });
    render(
      <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      `Export could not be queued: ${capMessage}`,
    );
  });

  it("shows the generic retry text when creating the export fails with a 500", async () => {
    post.mockRejectedValueOnce({
      status: false,
      type: "api_error",
      code: "error",
      detail: "Internal server error",
      message: "Internal server error",
      error: "Internal server error",
      result: "Internal server error",
      statusCode: 500,
    });
    render(
      <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Export could not be queued. Please retry.",
    );
  });
});

describe("BulkExportButton scope isolation", () => {
  const sampleFilter = [
    {
      column_id: "status",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "ERROR",
      },
    },
  ];

  async function renderCompletedJob(props = {}) {
    vi.useFakeTimers();
    post.mockResolvedValueOnce({ data: { id: "job-1", status: "queued" } });
    get.mockResolvedValueOnce({
      data: { id: "job-1", status: "completed", download_url: freshUrl },
    });
    const rendered = render(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={sampleFilter}
        attributeKeys={["customer.tier"]}
        {...props}
      />,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(screen.getByText("Download export")).toBeInTheDocument();
    return rendered;
  }

  it("clears a completed job when rowType, projectId, filters, or attributeKeys change but keeps it on equal filter contents", async () => {
    const { rerender } = await renderCompletedJob();
    get.mockClear();

    // New array reference with identical filter contents keeps Download export.
    rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={[{ ...sampleFilter[0] }]}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.getByText("Download export")).toBeInTheDocument();

    // Switching tab (rowType) clears Download export and does not re-poll.
    rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="spans"
        filters={sampleFilter}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(get).not.toHaveBeenCalled();

    cleanup();
    const byProject = await renderCompletedJob();
    byProject.rerender(
      <BulkExportButton
        projectId="project-b"
        rowType="traces"
        filters={sampleFilter}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();

    cleanup();
    const byFilter = await renderCompletedJob();
    byFilter.rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();

    cleanup();
    const byAttrs = await renderCompletedJob();
    byAttrs.rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={sampleFilter}
        attributeKeys={[]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();
  });

  it("cancels queued polling and unlocks controls on scope change, and clears polling errors", async () => {
    vi.useFakeTimers();
    post.mockResolvedValueOnce({ data: { id: "job-q", status: "queued" } });
    get.mockRejectedValueOnce(new Error("404"));
    const { rerender } = render(
      <BulkExportButton projectId="project-a" rowType="traces" filters={[]} />,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    });
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Export all rows" })).toBeDisabled();

    // Trigger polling error first.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not check export status.",
    );
    get.mockClear();

    rerender(
      <BulkExportButton projectId="project-b" rowType="traces" filters={[]} />,
    );
    expect(screen.queryByText(/Preparing export/)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry export status" }),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Export all rows" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Export options" })).toBeEnabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(get).not.toHaveBeenCalled();
  });

  it("ignores in-flight POST and download GET responses from earlier scopes including A-B-A returns", async () => {
    vi.useFakeTimers();
    let resolveFirstPost;
    let resolveSecondPost;
    post
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirstPost = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveSecondPost = resolve;
          }),
      );

    const { rerender } = render(
      <BulkExportButton projectId="project-a" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();

    // Switch A -> B: pending lock clears immediately.
    rerender(
      <BulkExportButton projectId="project-a" rowType="spans" filters={[]} />,
    );
    expect(screen.queryByText(/Preparing export/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Export all rows" })).toBeEnabled();

    // Return B -> A and start a second export while the first POST is still in flight.
    rerender(
      <BulkExportButton projectId="project-a" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();

    // Resolve first (stale) POST: must NOT adopt job-1 or clear the second export's lock.
    await act(async () => {
      resolveFirstPost({ data: { id: "job-1", status: "queued" } });
    });
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(get).not.toHaveBeenCalled();

    // Resolve second POST: job-2 is adopted and polled.
    get.mockResolvedValueOnce({
      data: { id: "job-2", status: "completed", download_url: freshUrl },
    });
    await act(async () => {
      resolveSecondPost({ data: { id: "job-2", status: "queued" } });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(get).toHaveBeenCalledWith("/tracer/bulk-exports/job-2/");
    expect(screen.getByText("Download export")).toBeInTheDocument();

    // In-flight download GET aborted by scope change must not click or show error.
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    let resolveDownload;
    get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveDownload = resolve;
        }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Download export" }));
    rerender(
      <BulkExportButton projectId="project-a" rowType="spans" filters={[]} />,
    );
    await act(async () => {
      resolveDownload({
        data: { id: "job-2", status: "completed", download_url: freshUrl },
      });
    });
    expect(click).not.toHaveBeenCalled();
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();
  });
});

describe("stale export fields", () => {
  const fullColumns = [
    { id: "trace_id", name: "Trace Id" },
    { id: "customer.tier", name: "customer.tier" },
  ];
  const baseColumns = [{ id: "trace_id", name: "Trace Id" }];

  async function pickFields(labels, catalog = fullColumns) {
    get.mockResolvedValueOnce({ data: { fields: catalog } });
    fireEvent.click(screen.getByRole("button", { name: "Export options" }));
    await screen.findByLabelText(labels[0]);
    fireEvent.click(screen.getByLabelText("Select all fields"));
    for (const label of labels) {
      fireEvent.click(screen.getByLabelText(label));
    }
    fireEvent.click(screen.getByRole("button", { name: "Apply options" }));
  }

  it("drops fields removed when a custom attribute column is hidden and notifies", async () => {
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockResolvedValueOnce({ data: { fields: baseColumns } });
    post.mockResolvedValueOnce({ data: { id: "job", status: "failed" } });

    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    expect(get).toHaveBeenCalledWith("/tracer/bulk-exports/", {
      params: {
        project_id: "project",
        row_type: "traces",
        filters: JSON.stringify({ filters: [], attribute_keys: [] }),
      },
    });
    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_id"],
        filters: { filters: [], attribute_keys: [] },
      }),
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "Fields no longer in this view were left out of the export.",
    );
  });

  it("skips catalog revalidation when filters and attributeKeys are unchanged", async () => {
    render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    post.mockResolvedValueOnce({ data: { id: "job", status: "failed" } });
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    expect(get).not.toHaveBeenCalled();
    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_id", "customer.tier"],
      }),
    );
  });

  it("drops fields removed when a SPAN_ATTRIBUTE filter is cleared", async () => {
    const spanAttrFilters = [
      {
        column_id: "customer.tier",
        filter_config: {
          col_type: "SPAN_ATTRIBUTE",
          filter_type: "text",
          filter_op: "equals",
          filter_value: "gold",
        },
      },
    ];
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={spanAttrFilters}
        attributeKeys={[]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockResolvedValueOnce({ data: { fields: baseColumns } });
    post.mockResolvedValueOnce({ data: { id: "job", status: "failed" } });

    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));

    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_id"],
      }),
    );
  });

  it("blocks export without posting when no picked fields remain in the view", async () => {
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockResolvedValue({ data: { fields: baseColumns } });

    const exportBtn = screen.getByRole("button", { name: "Export all rows" });
    fireEvent.click(exportBtn);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "None of the picked fields are in this view any more. Open Export options and pick fields again.",
    );
    expect(exportBtn).toBeEnabled();

    fireEvent.click(exportBtn);
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    expect(post).not.toHaveBeenCalled();
    expect(screen.getByRole("alert")).toHaveTextContent(
      "None of the picked fields are in this view any more. Open Export options and pick fields again.",
    );
    expect(exportBtn).toBeEnabled();
  });

  it("recovers cleanly and shows the fallback alert when catalog revalidation fails", async () => {
    const { rerender } = render(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    await pickFields(["Trace Id", "customer.tier"]);
    get.mockClear();

    rerender(
      <BulkExportButton
        projectId="project"
        rowType="traces"
        filters={[]}
        attributeKeys={[]}
      />,
    );
    get.mockRejectedValueOnce(new Error("network"));

    const exportBtn = screen.getByRole("button", { name: "Export all rows" });
    fireEvent.click(exportBtn);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Export could not be queued. Please retry.",
    );
    expect(post).not.toHaveBeenCalled();
    expect(exportBtn).toBeEnabled();
  });

  it("shows the server 400 detail message when creating the export fails", async () => {
    post.mockRejectedValueOnce({
      status: false,
      code: "invalid",
      detail: "fields: Unknown export field: x",
      message: "fields: Unknown export field: x",
      error: "fields: Unknown export field: x",
      result: "fields: Unknown export field: x",
      attr: "fields",
      details: { fields: ["Unknown export field: x"] },
      statusCode: 400,
    });
    render(
      <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Export could not be queued: fields: Unknown export field: x",
    );
  });
});

describe("BulkExportButton scope isolation", () => {
  const sampleFilter = [
    {
      column_id: "status",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "ERROR",
      },
    },
  ];

  async function renderCompletedJob(props = {}) {
    vi.useFakeTimers();
    post.mockResolvedValueOnce({ data: { id: "job-1", status: "queued" } });
    get.mockResolvedValueOnce({
      data: { id: "job-1", status: "completed", download_url: freshUrl },
    });
    const rendered = render(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={sampleFilter}
        attributeKeys={["customer.tier"]}
        {...props}
      />,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(screen.getByText("Download export")).toBeInTheDocument();
    return rendered;
  }

  it("clears a completed job when rowType, projectId, filters, or attributeKeys change but keeps it on equal filter contents", async () => {
    const { rerender } = await renderCompletedJob();
    get.mockClear();

    // New array reference with identical filter contents keeps Download export.
    rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={[{ ...sampleFilter[0] }]}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.getByText("Download export")).toBeInTheDocument();

    // Switching tab (rowType) clears Download export and does not re-poll.
    rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="spans"
        filters={sampleFilter}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(get).not.toHaveBeenCalled();

    cleanup();
    const byProject = await renderCompletedJob();
    byProject.rerender(
      <BulkExportButton
        projectId="project-b"
        rowType="traces"
        filters={sampleFilter}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();

    cleanup();
    const byFilter = await renderCompletedJob();
    byFilter.rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={[]}
        attributeKeys={["customer.tier"]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();

    cleanup();
    const byAttrs = await renderCompletedJob();
    byAttrs.rerender(
      <BulkExportButton
        projectId="project-a"
        rowType="traces"
        filters={sampleFilter}
        attributeKeys={[]}
      />,
    );
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();
  });

  it("cancels queued polling and unlocks controls on scope change, and clears polling errors", async () => {
    vi.useFakeTimers();
    post.mockResolvedValueOnce({ data: { id: "job-q", status: "queued" } });
    get.mockRejectedValueOnce(new Error("404"));
    const { rerender } = render(
      <BulkExportButton projectId="project-a" rowType="traces" filters={[]} />,
    );
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    });
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Export all rows" }),
    ).toBeDisabled();

    // Trigger polling error first.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not check export status.",
    );
    get.mockClear();

    rerender(
      <BulkExportButton projectId="project-b" rowType="traces" filters={[]} />,
    );
    expect(screen.queryByText(/Preparing export/)).not.toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry export status" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Export all rows" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Export options" }),
    ).toBeEnabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(get).not.toHaveBeenCalled();
  });

  it("ignores in-flight POST and download GET responses from earlier scopes including A-B-A returns", async () => {
    vi.useFakeTimers();
    let resolveFirstPost;
    let resolveSecondPost;
    post
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirstPost = resolve;
          }),
      )
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveSecondPost = resolve;
          }),
      );

    const { rerender } = render(
      <BulkExportButton projectId="project-a" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();

    // Switch A -> B: pending lock clears immediately.
    rerender(
      <BulkExportButton projectId="project-a" rowType="spans" filters={[]} />,
    );
    expect(screen.queryByText(/Preparing export/)).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Export all rows" }),
    ).toBeEnabled();

    // Return B -> A and start a second export while the first POST is still in flight.
    rerender(
      <BulkExportButton projectId="project-a" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();

    // Resolve first (stale) POST: must NOT adopt job-1 or clear the second export's lock.
    await act(async () => {
      resolveFirstPost({ data: { id: "job-1", status: "queued" } });
    });
    expect(screen.getByText(/Preparing export/)).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(get).not.toHaveBeenCalled();

    // Resolve second POST: job-2 is adopted and polled.
    get.mockResolvedValueOnce({
      data: { id: "job-2", status: "completed", download_url: freshUrl },
    });
    await act(async () => {
      resolveSecondPost({ data: { id: "job-2", status: "queued" } });
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(get).toHaveBeenCalledWith("/tracer/bulk-exports/job-2/");
    expect(screen.getByText("Download export")).toBeInTheDocument();

    // In-flight download GET aborted by scope change must not click or show error.
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    let resolveDownload;
    get.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolveDownload = resolve;
        }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Download export" }));
    rerender(
      <BulkExportButton projectId="project-a" rowType="spans" filters={[]} />,
    );
    await act(async () => {
      resolveDownload({
        data: { id: "job-2", status: "completed", download_url: freshUrl },
      });
    });
    expect(click).not.toHaveBeenCalled();
    expect(screen.queryByText("Download export")).not.toBeInTheDocument();
  });
});
