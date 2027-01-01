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

const { get, patch } = vi.hoisted(() => ({ get: vi.fn(), patch: vi.fn() }));
// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { post: vi.fn(), get, patch, delete: vi.fn() },
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  get.mockReset();
  patch.mockReset();
});

const base = {
  project_id: "project",
  row_type: "traces",
  filters: { filters: [] },
  format: "parquet",
  fields: [],
  compression: "none",
  interval: "hourly",
  last_run_at: null,
  enabled: true,
};
const bigquery = {
  ...base,
  id: "bq-1",
  destination: {
    type: "bigquery",
    project_id: "acme-analytics",
    dataset: "warehouse_ds",
    table: "observe_rows",
  },
};
const snowflake = {
  ...base,
  id: "sf-1",
  destination: {
    type: "snowflake",
    account: "acme-xy12345",
    user: "EXPORTER",
    warehouse: "EXPORT_WH",
    database: "ANALYTICS",
    schema: "PUBLIC",
    table: "OBSERVE_ROWS",
    role: "EXPORTER_ROLE",
  },
};

async function openEdit(schedule) {
  get.mockResolvedValueOnce({ data: { results: [schedule] } });
  render(
    <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
  const dialog = await screen.findByRole("dialog", {
    name: "Export schedules",
  });
  const edit = await within(dialog).findByRole("button", { name: /^Edit / });
  expect(edit).toBeEnabled();
  fireEvent.click(edit);
  return screen.findByRole("dialog", { name: "Edit export schedule" });
}

const type = (label, value) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("editing a warehouse schedule", () => {
  it("sends the whole changed BigQuery destination and no credentials", async () => {
    patch.mockResolvedValueOnce({ data: {} });
    await openEdit(bigquery);
    expect(screen.getByLabelText("Dataset")).toHaveValue("warehouse_ds");
    type("Table", "moved_rows");
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    const [url, body] = patch.mock.calls[0];
    expect(url).toBe("/tracer/export-schedules/bq-1/");
    expect(body).toEqual({
      destination: {
        type: "bigquery",
        project_id: "acme-analytics",
        dataset: "warehouse_ds",
        table: "moved_rows",
      },
    });
  });

  it("keeps the stored Snowflake credentials unless a new key is entered", async () => {
    patch.mockResolvedValue({ data: {} });
    await openEdit(snowflake);
    expect(screen.getByLabelText("Role (optional)")).toHaveValue(
      "EXPORTER_ROLE",
    );
    type("Warehouse", "OTHER_WH");
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][1].credentials).toBeUndefined();
    expect(patch.mock.calls[0][1].destination).toMatchObject({
      type: "snowflake",
      warehouse: "OTHER_WH",
      role: "EXPORTER_ROLE",
    });
  });

  it("replaces the credentials only with a new private key", async () => {
    patch.mockResolvedValueOnce({ data: {} });
    await openEdit(snowflake);
    type("Private key (PEM)", "-----BEGIN PRIVATE KEY-----");
    for (const label of ["Private key (PEM)", "Key passphrase (if encrypted)"])
      expect(
        screen
          .getByLabelText(label)
          .closest("[data-sentry-block].ph-no-capture"),
      ).not.toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
    expect(patch.mock.calls[0][1]).toEqual({
      credentials: { private_key: "-----BEGIN PRIVATE KEY-----" },
    });
  });
});
