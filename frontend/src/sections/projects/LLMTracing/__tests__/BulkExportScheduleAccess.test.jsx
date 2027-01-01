import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import BulkExportButton from "../BulkExportButton";
import BulkExportScheduleDialog from "../BulkExportScheduleDialog";

// Scheduled exports are changed only by the roles the API allows
// (futureagi/tracer/views/export_schedule.py): an organization Owner or Admin,
// or an Admin of this workspace. Every other role reads them.
const { post, get, patch, del, enqueueSnackbar } = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  patch: vi.fn(),
  del: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => access.canManage,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post, get, patch, delete: del },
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
  patch.mockReset();
  del.mockReset();
  access.canManage = true;
});

const NOTICE =
  /Only an organization Owner or Admin, or an Admin of this workspace/;
const REFUSAL =
  "Only an organization Owner or Admin, or an Admin of this workspace, can add, change or remove an integration.";
// The axios interceptor rejects with the response body spread onto the error.
const refused = () => ({ statusCode: 403, detail: REFUSAL });

const columns = [
  { id: "trace_id", name: "Trace Id" },
  { id: "trace_name", name: "Trace Name" },
];
const daily = {
  id: "sched-1",
  project_id: "project",
  row_type: "traces",
  filters: { filters: [] },
  format: "csv",
  fields: [],
  compression: "none",
  destination: { bucket: "daily-bucket", prefix: "walk/", region: "us-east-1" },
  interval: "daily",
  last_run_at: null,
  enabled: true,
  created_at: "2026-11-01T00:00:00Z",
  updated_at: "2026-11-01T00:00:00Z",
};

function renderButton() {
  render(
    <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
  );
}

async function openSchedules() {
  get.mockResolvedValueOnce({ data: { results: [daily] } });
  renderButton();
  fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
  const dialog = await screen.findByRole("dialog", {
    name: "Export schedules",
  });
  await within(dialog).findByText(/daily-bucket\/walk\//);
  return dialog;
}

function renderScheduleDialog() {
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
}

async function chooseDestination(label) {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Destination" }));
  fireEvent.click(await screen.findByRole("option", { name: label }));
}

function fill(values) {
  for (const [label, value] of values) {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  }
}

const bigQuery = [
  ["GCP project ID", "acme-analytics"],
  ["Dataset", "warehouse_ds"],
  ["Table", "observe_rows"],
  ["Service account JSON", '{"type": "service_account"}'],
];

it("creates a schedule from the export menu for a role that may", async () => {
  get.mockResolvedValue({ data: { fields: columns } });
  post.mockResolvedValueOnce({ data: daily });
  const filters = [
    {
      column_id: "created_at",
      filter_config: {
        filter_type: "datetime",
        filter_op: "between",
        filter_value: ["2026-11-01T00:00:00Z", "2026-11-08T00:00:00Z"],
      },
    },
  ];
  render(
    <BulkExportButton
      projectId="project"
      rowType="traces"
      filters={filters}
      attributeKeys={["customer_tier"]}
    />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Schedule export" }));
  await screen.findByLabelText("Trace Name");
  const hint = screen.getByText(/the first full day from now/);
  expect(hint).toHaveTextContent(
    "no run goes back further than that range (at least two days)",
  );
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "File format" }));
  fireEvent.click(await screen.findByRole("option", { name: "Parquet" }));
  fill([
    ["Bucket", "export-bucket"],
    ["Region", "eu-west-1"],
    ["Access key ID", "key-id"],
    ["Secret access key", "key-value"],
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
  await waitFor(() =>
    expect(post).toHaveBeenCalledWith("/tracer/export-schedules/", {
      project_id: "project",
      row_type: "traces",
      filters: { filters, attribute_keys: ["customer_tier"] },
      format: "parquet",
      fields: [],
      compression: "none",
      interval: "daily",
      destination: { bucket: "export-bucket", region: "eu-west-1", prefix: "" },
      credentials: {
        aws_access_key_id: "key-id",
        aws_secret_access_key: "key-value",
      },
    }),
  );
  await waitFor(() =>
    expect(enqueueSnackbar).toHaveBeenCalledWith("Export schedule created", {
      variant: "success",
    }),
  );
});

it("shows why the server did not accept a new schedule", async () => {
  renderScheduleDialog();
  await screen.findByLabelText("Trace Name");
  fill([
    ["Bucket", "export-bucket"],
    ["Region", "eu-west-1"],
    ["Access key ID", "key-id"],
    ["Secret access key", "key-value"],
  ]);
  post.mockRejectedValueOnce({
    statusCode: 400,
    detail: "Export credential encryption is not configured.",
  });
  fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Export credential encryption is not configured.",
  );
  expect(enqueueSnackbar).not.toHaveBeenCalled();
});

describe("scheduled exports for a role that cannot change them", () => {
  it("disables Schedule export and keeps one-off exports and the list open", () => {
    access.canManage = false;
    renderButton();
    const schedule = screen.getByRole("button", { name: "Schedule export" });
    expect(schedule).toBeDisabled();
    fireEvent.click(schedule);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Export all rows" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Export options" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Manage schedules" }),
    ).toBeEnabled();
  });

  it("keeps Export options usable", async () => {
    access.canManage = false;
    get.mockResolvedValue({ data: { fields: columns } });
    renderButton();
    fireEvent.click(screen.getByRole("button", { name: "Export options" }));
    await screen.findByLabelText("Trace Name");
    expect(screen.getByRole("button", { name: "Apply options" })).toBeEnabled();
    expect(screen.queryByText(NOTICE)).toBeNull();
  });

  it("shows the schedules read-only with one notice", async () => {
    access.canManage = false;
    const dialog = await openSchedules();
    expect(within(dialog).getAllByText(NOTICE)).toHaveLength(1);
    const toggle = within(dialog).getByRole("switch", { name: /enabled/i });
    expect(toggle).toBeChecked();
    expect(toggle).toBeDisabled();
    const edit = within(dialog).getByRole("button", { name: /^Edit / });
    const remove = within(dialog).getByRole("button", { name: /^Delete / });
    expect(edit).toBeDisabled();
    expect(remove).toBeDisabled();
    fireEvent.click(toggle);
    fireEvent.click(remove);
    expect(patch).not.toHaveBeenCalled();
    expect(del).not.toHaveBeenCalled();
    expect(
      screen.queryByRole("dialog", { name: /delete export schedule/i }),
    ).toBeNull();
  });

  it("shows the schedule form with Create schedule and Test connection disabled", async () => {
    access.canManage = false;
    renderScheduleDialog();
    await screen.findByLabelText("Trace Name");
    expect(screen.getAllByText(NOTICE)).toHaveLength(1);
    await chooseDestination("BigQuery");
    fill(bigQuery);
    expect(
      screen.getByRole("button", { name: "Create schedule" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Test connection" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    expect(post).not.toHaveBeenCalled();
  });
});

describe("a refused schedule request shows the server's reason", () => {
  it("on create", async () => {
    renderScheduleDialog();
    await screen.findByLabelText("Trace Name");
    expect(screen.queryByText(NOTICE)).toBeNull();
    fill([
      ["Bucket", "export-bucket"],
      ["Region", "us-east-1"],
      ["Access key ID", "key-id"],
      ["Secret access key", "key-value"],
    ]);
    post.mockRejectedValueOnce(refused());
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(REFUSAL);
  });

  it("on a connection test", async () => {
    renderScheduleDialog();
    await screen.findByLabelText("Trace Name");
    await chooseDestination("BigQuery");
    fill(bigQuery);
    post.mockRejectedValueOnce(refused());
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }));
    expect(await screen.findByText(REFUSAL)).toBeInTheDocument();
  });

  it("on the enable toggle", async () => {
    const dialog = await openSchedules();
    expect(within(dialog).queryByText(NOTICE)).toBeNull();
    patch.mockRejectedValueOnce(refused());
    fireEvent.click(within(dialog).getByRole("switch", { name: /enabled/i }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(REFUSAL);
  });

  it("on delete", async () => {
    const dialog = await openSchedules();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Delete / }));
    const confirm = await screen.findByRole("dialog", {
      name: /delete export schedule/i,
    });
    del.mockRejectedValueOnce(refused());
    fireEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(REFUSAL);
  });

  it("on an edit, also when the error keeps the raw response", async () => {
    const dialog = await openSchedules();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Edit / }));
    const prefix = await screen.findByLabelText("Prefix");
    fireEvent.change(prefix, { target: { value: "walk/next/" } });
    patch.mockRejectedValueOnce({
      response: { status: 403, data: { detail: REFUSAL } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(REFUSAL);
  });
});

const validation = (message, attr = "private_key") => ({
  statusCode: 400,
  type: "validation_error",
  code: "invalid",
  detail: message,
  message,
  result: message,
  details: { [attr]: [message] },
  attr,
});

const snowflakeSchedule = {
  ...daily,
  id: "sched-sf-1",
  format: "parquet",
  destination: {
    type: "snowflake",
    account: "acme-xy12345",
    user: "export_bot",
    warehouse: "compute_wh",
    database: "analytics",
    schema: "public",
    table: "observe_rows",
  },
};

describe("a validation error on a schedule mutation shows the API field message", () => {
  it("on warehouse edit with interceptor spread shape", async () => {
    const serverMessage =
      "private_key: Paste the RSA private key (PEM) registered for the Snowflake user.";
    get.mockResolvedValueOnce({ data: { results: [snowflakeSchedule] } });
    renderButton();
    fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Export schedules",
    });
    await within(dialog).findByText(
      /snowflake:\/\/acme-xy12345\/analytics\.public\.observe_rows/,
    );
    fireEvent.click(within(dialog).getByRole("button", { name: /^Edit / }));
    const keyField = await screen.findByLabelText("Private key (PEM)");
    fireEvent.change(keyField, { target: { value: "not a key" } });
    patch.mockRejectedValueOnce(validation(serverMessage));
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(serverMessage);
    expect(alert).not.toHaveTextContent("Check the destination and retry.");
  });

  it("on S3 edit with raw Axios response shape", async () => {
    const serverMessage =
      "destination: bucket: This value does not match the required pattern.";
    const dialog = await openSchedules();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Edit / }));
    const bucket = await screen.findByLabelText("Bucket");
    fireEvent.change(bucket, { target: { value: "AB" } });
    patch.mockRejectedValueOnce({
      response: { status: 400, data: { message: serverMessage } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(serverMessage);
  });

  it("on the enable toggle", async () => {
    const serverMessage = "fields: Unknown export field: removed_col";
    const dialog = await openSchedules();
    patch.mockRejectedValueOnce(validation(serverMessage, "fields"));
    fireEvent.click(within(dialog).getByRole("switch", { name: /enabled/i }));
    const alert = await within(dialog).findByRole("alert");
    expect(alert).toHaveTextContent(serverMessage);
    expect(alert).not.toHaveTextContent("Please retry.");
  });

  it("on create", async () => {
    const serverMessage =
      "destination: bucket: This value does not match the required pattern.";
    renderScheduleDialog();
    await screen.findByLabelText("Trace Name");
    fill([
      ["Bucket", "AB"],
      ["Region", "us-east-1"],
      ["Access key ID", "key-id"],
      ["Secret access key", "key-value"],
    ]);
    post.mockRejectedValueOnce(validation(serverMessage, "destination"));
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(serverMessage);
  });

  it("keeps the generic fallback for 5xx responses with internal details", async () => {
    const dialog = await openSchedules();
    fireEvent.click(within(dialog).getByRole("button", { name: /^Edit / }));
    const prefix = await screen.findByLabelText("Prefix");
    fireEvent.change(prefix, { target: { value: "walk/next/" } });
    patch.mockRejectedValueOnce({
      statusCode: 500,
      result: "Code: 159. DB::Exception: Query exceeded memory limit",
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Could not update export schedule. Check the destination and retry.",
    );
    expect(alert).not.toHaveTextContent("DB::Exception");
  });
});
