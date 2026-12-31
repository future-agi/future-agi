import { afterEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import BulkExportButton from "../BulkExportButton";
import BulkExportScheduleDialog from "../BulkExportScheduleDialog";

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post, get },
}));
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
const columns = [
  { id: "trace_id", name: "Trace Id" },
  { id: "trace_name", name: "Trace Name" },
  { id: "output", name: "Output" },
];

function renderScheduleDialog(filters = { filters: [] }) {
  render(
    <BulkExportScheduleDialog
      schedule
      projectId="project"
      rowType="traces"
      filters={filters}
      format="csv"
      initialFields={[]}
      initialCompression="none"
      onApply={vi.fn()}
      onClose={vi.fn()}
    />,
  );
}

async function pickOptions() {
  await screen.findByLabelText("Trace Name");
  fireEvent.click(screen.getByLabelText("Select all fields"));
  fireEvent.click(screen.getByLabelText("Trace Name"));
  fireEvent.click(screen.getByLabelText("Trace Id"));
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Compression" }));
  fireEvent.click(await screen.findByRole("option", { name: "Gzip" }));
}

async function chooseOptions(button) {
  get.mockResolvedValue({ data: { fields: columns } });
  fireEvent.click(screen.getByRole("button", { name: button }));
  await pickOptions();
}

it("sends selection order and compression for a one-off export", async () => {
  post.mockResolvedValue({ data: { id: "job", status: "queued" } });
  render(
    <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
  );
  await chooseOptions("Export options");
  fireEvent.click(screen.getByRole("button", { name: "Apply options" }));
  fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith(
      "/tracer/bulk-exports/",
      expect.objectContaining({
        fields: ["trace_name", "trace_id"],
        compression: "gzip",
      }),
    ),
  );
});

it("select all retains the empty-list all-fields contract", async () => {
  post.mockResolvedValue({ data: {} });
  render(<BulkExportButton projectId="project" rowType="traces" />);
  await chooseOptions("Export options");
  fireEvent.click(screen.getByLabelText("Select all fields"));
  fireEvent.click(screen.getByRole("button", { name: "Apply options" }));
  fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith(
      expect.any(String),
      expect.objectContaining({ fields: [] }),
    ),
  );
});

it("includes options in the schedule form payload", async () => {
  get.mockResolvedValue({ data: { fields: columns } });
  post.mockResolvedValue({ data: {} });
  renderScheduleDialog();
  await pickOptions();
  for (const [label, value] of [
    ["Bucket", "export-bucket"],
    ["Region", "us-east-1"],
    ["Access key ID", "test-id"],
    ["Secret access key", "test-secret"],
  ]) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
  fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith(
      "/tracer/export-schedules/",
      expect.objectContaining({
        fields: ["trace_name", "trace_id"],
        compression: "gzip",
        interval: "daily",
      }),
    ),
  );
});

it.each([false, true])(
  "loads the custom attribute catalog for schedule=%s",
  async (scheduled) => {
    const attributeKeys = ["customer_tier", "metadata.path,with-comma"];
    const filters = [
      {
        column_id: "customer_tier",
        filter_config: {
          col_type: "SPAN_ATTRIBUTE",
          filter_type: "text",
          filter_op: "equals",
          filter_value: "gold",
        },
      },
    ];
    get.mockResolvedValue({
      data: {
        fields: [...columns, ...attributeKeys.map((id) => ({ id, name: id }))],
      },
    });
    post.mockResolvedValue({ data: {} });
    if (scheduled) {
      renderScheduleDialog({ filters, attribute_keys: attributeKeys });
    } else {
      render(
        <BulkExportButton
          projectId="project"
          rowType="traces"
          filters={filters}
          attributeKeys={attributeKeys}
        />,
      );
      fireEvent.click(screen.getByRole("button", { name: "Export options" }));
    }
    await screen.findByLabelText("customer_tier");
    expect(get).toHaveBeenCalledWith("/tracer/bulk-exports/", {
      params: {
        project_id: "project",
        row_type: "traces",
        filters: JSON.stringify({ filters, attribute_keys: attributeKeys }),
      },
    });
    fireEvent.click(screen.getByLabelText("Select all fields"));
    fireEvent.click(screen.getByLabelText("metadata.path,with-comma"));
    fireEvent.click(screen.getByLabelText("Trace Id"));
    fireEvent.click(screen.getByLabelText("customer_tier"));
    if (scheduled) {
      for (const [label, value] of [
        ["Bucket", "export-bucket"],
        ["Region", "us-east-1"],
        ["Access key ID", "test-id"],
        ["Secret access key", "test-secret"],
      ]) {
        fireEvent.change(screen.getByLabelText(label), { target: { value } });
      }
      fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Apply options" }));
      fireEvent.click(screen.getByRole("button", { name: "Export all rows" }));
    }
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        scheduled ? "/tracer/export-schedules/" : "/tracer/bulk-exports/",
        expect.objectContaining({
          fields: ["metadata.path,with-comma", "trace_id", "customer_tier"],
          filters: { filters, attribute_keys: attributeKeys },
        }),
      ),
    );
  },
);
