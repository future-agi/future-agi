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
import { getRequestedTraceAttributeKeys } from "../traceAttributeRequest";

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
