import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import BulkExportButton from "../BulkExportButton";
import BulkExportScheduleDialog from "../BulkExportScheduleDialog";

const { post, get, enqueueSnackbar } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post, get, patch: vi.fn(), delete: vi.fn() },
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar,
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  get.mockReset();
  post.mockReset();
});

const columns = [
  { id: "trace_id", name: "Trace Id" },
  { id: "trace_name", name: "Trace Name" },
];

async function openScheduleForm(destinationLabel) {
  get.mockResolvedValue({ data: { fields: columns } });
  render(
    <BulkExportScheduleDialog
      schedule
      projectId="project"
      rowType="traces"
      filters={{ filters: [] }}
      format="csv"
      initialFields={[]}
      initialCompression="none"
      onApply={vi.fn()}
      onClose={vi.fn()}
    />,
  );
  await screen.findByLabelText("Trace Name");
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
  fireEvent.click(
    await screen.findByRole("option", { name: destinationLabel }),
  );
}

function fill(values) {
  for (const [label, value] of values) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
}

const serviceAccount = JSON.stringify({
  type: "service_account",
  client_email: "exporter@acme.iam.gserviceaccount.com",
  private_key: "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n",
});

describe("warehouse export destinations", () => {
  it("creates a BigQuery schedule as uncompressed Parquet", async () => {
    post.mockResolvedValueOnce({ data: {} });
    await openScheduleForm("BigQuery");
    expect(screen.queryByLabelText("Bucket")).toBeNull();
    const create = screen.getByRole("button", { name: "Create schedule" });
    expect(create).toBeDisabled();
    fill([
      ["GCP project ID", "acme-analytics"],
      ["Dataset", "warehouse_ds"],
      ["Table", "observe_rows"],
      ["Service account JSON", serviceAccount],
    ]);
    expect(screen.getByLabelText("Service account JSON")).toHaveAttribute(
      "autocomplete",
      "off",
    );
    expect(
      screen
        .getByLabelText("Service account JSON")
        .closest("[data-sentry-block].ph-no-capture"),
    ).not.toBeNull();
    fireEvent.click(create);
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/tracer/export-schedules/");
    expect(body.format).toBe("parquet");
    expect(body.compression).toBe("none");
    expect(body.destination).toEqual({
      type: "bigquery",
      project_id: "acme-analytics",
      dataset: "warehouse_ds",
      table: "observe_rows",
    });
    expect(body.credentials).toEqual({ service_account_json: serviceAccount });
  });

  it("creates a Snowflake schedule with key-pair credentials", async () => {
    post.mockResolvedValueOnce({ data: {} });
    await openScheduleForm("Snowflake");
    fill([
      ["Account", "acme-xy12345"],
      ["User", "EXPORTER"],
      ["Warehouse", "EXPORT_WH"],
      ["Database", "ANALYTICS"],
      ["Schema", "PUBLIC"],
      ["Table", "OBSERVE_ROWS"],
      ["Private key (PEM)", "-----BEGIN PRIVATE KEY-----"],
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [, body] = post.mock.calls[0];
    expect(body.destination).toEqual({
      type: "snowflake",
      account: "acme-xy12345",
      user: "EXPORTER",
      warehouse: "EXPORT_WH",
      database: "ANALYTICS",
      schema: "PUBLIC",
      table: "OBSERVE_ROWS",
    });
    expect(body.credentials).toEqual({
      private_key: "-----BEGIN PRIVATE KEY-----",
    });
    expect(body.format).toBe("parquet");
  });

  it("sends the Snowflake role and key passphrase and the BigQuery location when filled", async () => {
    post.mockResolvedValue({ data: {} });
    await openScheduleForm("Snowflake");
    fill([
      ["Account", "acme-xy12345"],
      ["User", "EXPORTER"],
      ["Warehouse", "EXPORT_WH"],
      ["Database", "ANALYTICS"],
      ["Schema", "PUBLIC"],
      ["Table", "OBSERVE_ROWS"],
      ["Role (optional)", "EXPORTER_ROLE"],
      ["Private key (PEM)", "-----BEGIN ENCRYPTED PRIVATE KEY-----"],
      ["Key passphrase (if encrypted)", "hunter2"],
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [, body] = post.mock.calls[0];
    expect(body.destination.role).toBe("EXPORTER_ROLE");
    expect(body.credentials.private_key_passphrase).toBe("hunter2");
  });

  it("tests the connection and shows the safe result", async () => {
    await openScheduleForm("BigQuery");
    fill([
      ["GCP project ID", "acme-analytics"],
      ["Dataset", "warehouse_ds"],
      ["Table", "observe_rows"],
      ["Service account JSON", serviceAccount],
    ]);
    post.mockResolvedValueOnce({ data: { ok: true, error: null } });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText("Connection succeeded")).toBeTruthy();
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/tracer/export-schedules/test-connection/");
    expect(body.project_id).toBe("project");
    expect(body.destination.type).toBe("bigquery");
    post.mockResolvedValueOnce({
      data: { ok: false, error: "BigQuery denied permission to the dataset." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(
      await screen.findByText("BigQuery denied permission to the dataset."),
    ).toBeTruthy();
  });

  it("lists warehouse schedules by table and edits them with the warehouse form, not the S3 one", async () => {
    get.mockResolvedValueOnce({
      data: {
        results: [
          {
            id: "wh-1",
            project_id: "project",
            row_type: "traces",
            filters: { filters: [] },
            format: "parquet",
            fields: [],
            compression: "none",
            destination: {
              type: "bigquery",
              project_id: "acme-analytics",
              dataset: "warehouse_ds",
              table: "observe_rows",
            },
            interval: "daily",
            last_run_at: null,
            enabled: true,
            created_at: "2026-11-01T00:00:00Z",
            updated_at: "2026-11-01T00:00:00Z",
          },
        ],
      },
    });
    render(
      <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
    expect(
      await screen.findByText(
        /bigquery:\/\/acme-analytics\.warehouse_ds\.observe_rows/,
      ),
    ).toBeTruthy();
    // Warehouse schedules are editable (r3): the edit form is the warehouse
    // one, never the S3 bucket form.
    fireEvent.click(
      screen.getByRole("button", {
        name: "Edit bigquery://acme-analytics.warehouse_ds.observe_rows",
      }),
    );
    expect(await screen.findByLabelText("Dataset")).toHaveValue("warehouse_ds");
    expect(screen.queryByLabelText("Bucket")).toBeNull();
  });
});
