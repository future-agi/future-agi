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

const { post, get, patch, del, enqueueSnackbar, canManage } = vi.hoisted(
  () => ({
    post: vi.fn(),
    get: vi.fn(),
    patch: vi.fn(),
    del: vi.fn(),
    enqueueSnackbar: vi.fn(),
    canManage: vi.fn(() => true),
  }),
);
// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: canManage,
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
  canManage.mockReturnValue(true);
});

const columns = [
  { id: "trace_id", name: "Trace Id" },
  { id: "trace_name", name: "Trace Name" },
];

const daily = {
  id: "sched /1",
  project_id: "project",
  row_type: "traces",
  filters: { filters: [] },
  format: "csv",
  fields: [],
  compression: "none",
  destination: {
    bucket: "daily-bucket",
    prefix: "walk/",
    region: "us-east-1",
  },
  interval: "daily",
  last_run_at: null,
  enabled: true,
  created_at: "2026-11-01T00:00:00Z",
  updated_at: "2026-11-01T00:00:00Z",
};
const hourly = {
  ...daily,
  id: "sched-2",
  row_type: "spans",
  format: "parquet",
  interval: "hourly",
  enabled: false,
  last_run_at: "2026-11-17T10:00:00Z",
  destination: { bucket: "hourly-bucket", prefix: "", region: "eu-west-1" },
};
const detailPath = "/tracer/export-schedules/sched%20%2F1/";

function renderButton() {
  render(
    <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
  );
}

async function openSchedules(results = [daily, hourly]) {
  get.mockResolvedValueOnce({ data: { results } });
  renderButton();
  fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
  return screen.findByRole("dialog", { name: "Export schedules" });
}

function rowFor(bucket) {
  return screen
    .getAllByRole("listitem")
    .find((item) => within(item).queryByText(new RegExp(bucket)));
}

describe("export schedule management", () => {
  it("lists the project's schedules without credentials", async () => {
    const dialog = await openSchedules();
    expect(get).toHaveBeenCalledWith("/tracer/export-schedules/", {
      params: { project_id: "project" },
    });
    await within(dialog).findByText(/daily-bucket\/walk\//);
    const first = rowFor("daily-bucket");
    expect(first).toHaveTextContent(/traces/i);
    expect(first).toHaveTextContent(/daily/i);
    expect(first).toHaveTextContent(/csv/i);
    expect(first).toHaveTextContent(/never/i);
    expect(
      within(first).getByRole("switch", { name: /enabled/i }),
    ).toBeChecked();
    const second = rowFor("hourly-bucket");
    expect(second).toHaveTextContent(/spans/i);
    expect(second).toHaveTextContent(/hourly/i);
    expect(second).toHaveTextContent(/parquet/i);
    expect(
      within(second).getByRole("switch", { name: /enabled/i }),
    ).not.toBeChecked();
    expect(dialog).not.toHaveTextContent(/secret|access key/i);
  });

  it("shows how each schedule is doing", async () => {
    const soon = new Date(Date.now() + 3600_000).toISOString();
    const past = new Date(Date.now() - 3600_000).toISOString();
    const at = (bucket, changes) => ({
      ...daily,
      id: bucket,
      destination: { ...daily.destination, bucket },
      last_status: null,
      last_error: null,
      next_run_at: soon,
      ...changes,
    });
    await openSchedules([
      at("new-bucket", {}),
      at("done-bucket", {
        last_run_at: "2026-11-17T10:00:00Z",
        last_status: "completed",
      }),
      at("busy-bucket", { last_status: "running", next_run_at: past }),
      at("failing-bucket", {
        last_status: "failed",
        last_error: "Export could not be completed. Please retry.",
        next_run_at: past,
      }),
      at("off-bucket", { enabled: false, next_run_at: null }),
    ]);
    await screen.findByText(/new-bucket/);

    expect(rowFor("new-bucket")).toHaveTextContent(
      `Never exported · Next run after ${new Date(soon).toLocaleString()}`,
    );
    expect(rowFor("done-bucket")).toHaveTextContent(
      `Exported up to ${new Date("2026-11-17T10:00:00Z").toLocaleString()}`,
    );
    expect(rowFor("done-bucket")).not.toHaveTextContent(/failed/i);
    expect(rowFor("busy-bucket")).toHaveTextContent("Exporting now");
    expect(rowFor("failing-bucket")).toHaveTextContent(
      "Last attempt failed: Export could not be completed. Please retry.",
    );
    expect(rowFor("failing-bucket")).toHaveTextContent("Last run failed");
    expect(rowFor("failing-bucket")).not.toHaveTextContent(/next run/i);
    expect(rowFor("off-bucket")).not.toHaveTextContent(/next run/i);
  });

  it("says how a failed schedule is tried again, while it is on", async () => {
    const failed = {
      ...daily,
      last_status: "failed",
      last_error: "Export could not be completed. Please retry.",
      next_run_at: "2026-11-02T00:15:00Z",
    };
    const hint = /tried again after a wait of up to one day/;
    await openSchedules([failed]);
    expect(await screen.findByText(hint)).toBeInTheDocument();

    patch.mockResolvedValueOnce({
      data: { ...failed, enabled: false, next_run_at: null },
    });
    fireEvent.click(screen.getByRole("switch", { name: /enabled/i }));
    await waitFor(() => expect(screen.queryByText(hint)).toBeNull());
    expect(patch).toHaveBeenCalledWith(detailPath, { enabled: false });
  });

  it("shows a failed run to a member without the re-save hint", async () => {
    canManage.mockReturnValue(false);
    await openSchedules([{ ...daily, last_status: "failed" }]);
    await screen.findByText(/daily-bucket\/walk\//);
    expect(rowFor("daily-bucket")).toHaveTextContent("Last run failed");
    expect(rowFor("daily-bucket")).toHaveTextContent(
      "Last attempt failed: Export could not be completed.",
    );
    expect(rowFor("daily-bucket")).not.toHaveTextContent(
      "Save the schedule to run it as you.",
    );
  });

  it("saves a failed schedule unchanged so it runs as the admin", async () => {
    await openSchedules([{ ...daily, last_status: "failed" }]);
    await screen.findByText(/daily-bucket\/walk\//);
    fireEvent.click(
      within(rowFor("daily-bucket")).getByRole("button", { name: /edit/i }),
    );
    const save = await screen.findByRole("button", { name: "Save changes" });
    expect(save).toBeEnabled();
    patch.mockResolvedValueOnce({ data: { ...daily, last_status: "failed" } });
    fireEvent.click(save);
    await waitFor(() => expect(patch).toHaveBeenCalledWith(detailPath, {}));
  });

  it("saves a failed warehouse schedule unchanged", async () => {
    const warehouse = {
      ...daily,
      format: "parquet",
      last_status: "failed",
      destination: {
        type: "bigquery",
        project_id: "gcp",
        dataset: "ds",
        table: "tbl",
      },
    };
    await openSchedules([warehouse]);
    await screen.findByText(/bigquery:\/\/gcp\.ds\.tbl/);
    fireEvent.click(
      within(rowFor("bigquery")).getByRole("button", { name: /edit/i }),
    );
    const save = await screen.findByRole("button", { name: "Save changes" });
    expect(save).toBeEnabled();
    patch.mockResolvedValueOnce({ data: warehouse });
    fireEvent.click(save);
    await waitFor(() => expect(patch).toHaveBeenCalledWith(detailPath, {}));
  });

  it("keeps Save disabled for an unchanged healthy schedule", async () => {
    await openSchedules([{ ...daily, last_status: "completed" }]);
    await screen.findByText(/daily-bucket\/walk\//);
    fireEvent.click(
      within(rowFor("daily-bucket")).getByRole("button", { name: /edit/i }),
    );
    expect(
      await screen.findByRole("button", { name: "Save changes" }),
    ).toBeDisabled();
  });

  it("shows the empty state", async () => {
    const dialog = await openSchedules([]);
    expect(
      await within(dialog).findByText("No export schedules yet."),
    ).toBeInTheDocument();
  });

  it("shows a loading state, then an error with retry", async () => {
    let reject;
    get.mockImplementationOnce(
      () =>
        new Promise((_, rejectRequest) => {
          reject = rejectRequest;
        }),
    );
    renderButton();
    fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
    const dialog = await screen.findByRole("dialog", {
      name: "Export schedules",
    });
    expect(within(dialog).getByRole("status")).toHaveTextContent(/loading/i);
    reject(new Error("down"));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      /could not load export schedules/i,
    );
    get.mockResolvedValueOnce({ data: { results: [daily] } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Retry" }));
    await within(dialog).findByText(/daily-bucket\/walk\//);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("toggles enabled with a PATCH", async () => {
    await openSchedules();
    await screen.findByText(/daily-bucket\/walk\//);
    patch.mockResolvedValueOnce({ data: { ...daily, enabled: false } });
    const toggle = within(rowFor("daily-bucket")).getByRole("switch", {
      name: /enabled/i,
    });
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith(detailPath, { enabled: false }),
    );
    await waitFor(() => expect(toggle).not.toBeChecked());
  });

  it("edits only changed fields, keeps the prefix slash and toasts", async () => {
    await openSchedules();
    await screen.findByText(/daily-bucket\/walk\//);
    fireEvent.click(
      within(rowFor("daily-bucket")).getByRole("button", { name: /edit/i }),
    );
    const prefix = await screen.findByLabelText("Prefix");
    expect(prefix).toHaveValue("walk/");
    expect(screen.getByLabelText("Bucket")).toHaveValue("daily-bucket");
    expect(screen.getByLabelText("Access key ID")).toHaveValue("");
    expect(screen.getByLabelText("Secret access key")).toHaveValue("");
    fireEvent.change(prefix, { target: { value: "walk/next/" } });
    patch.mockResolvedValueOnce({
      data: {
        ...daily,
        destination: { ...daily.destination, prefix: "walk/next/" },
      },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith(detailPath, {
        destination: {
          bucket: "daily-bucket",
          region: "us-east-1",
          prefix: "walk/next/",
        },
      }),
    );
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Export schedule updated",
        expect.objectContaining({ variant: "success" }),
      ),
    );
    expect(await screen.findByText(/daily-bucket\/walk\/next\//)).toBeVisible();
  });

  it("sends new credentials only when both are entered", async () => {
    await openSchedules();
    await screen.findByText(/daily-bucket\/walk\//);
    fireEvent.click(
      within(rowFor("daily-bucket")).getByRole("button", { name: /edit/i }),
    );
    await screen.findByLabelText("Interval");
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Interval" }));
    fireEvent.click(await screen.findByRole("option", { name: "Hourly" }));
    fireEvent.change(screen.getByLabelText("Access key ID"), {
      target: { value: "new-id" },
    });
    expect(screen.getByRole("button", { name: "Save changes" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Secret access key"), {
      target: { value: "new-secret" },
    });
    patch.mockResolvedValueOnce({ data: { ...daily, interval: "hourly" } });
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() =>
      expect(patch).toHaveBeenCalledWith(detailPath, {
        interval: "hourly",
        credentials: {
          aws_access_key_id: "new-id",
          aws_secret_access_key: "new-secret",
        },
      }),
    );
    await screen.findByText(/daily-bucket\/walk\//);
    expect(screen.queryByDisplayValue("new-secret")).not.toBeInTheDocument();
  });

  it("deletes a schedule after confirming", async () => {
    await openSchedules();
    await screen.findByText(/daily-bucket\/walk\//);
    fireEvent.click(
      within(rowFor("daily-bucket")).getByRole("button", { name: /delete/i }),
    );
    expect(del).not.toHaveBeenCalled();
    const confirm = await screen.findByRole("dialog", {
      name: /delete export schedule/i,
    });
    del.mockResolvedValueOnce({ status: 204 });
    fireEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(del).toHaveBeenCalledWith(detailPath));
    await waitFor(() =>
      expect(screen.queryByText(/daily-bucket/)).not.toBeInTheDocument(),
    );
    expect(screen.getByText(/hourly-bucket/)).toBeInTheDocument();
  });
});

describe("schedule creation", () => {
  it("posts the prefix exactly as typed and shows a success toast", async () => {
    get.mockResolvedValue({ data: { fields: columns } });
    post.mockResolvedValueOnce({ data: { ...daily } });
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
    for (const [label, value] of [
      ["Bucket", "export-bucket"],
      ["Region", "us-east-1"],
      ["Prefix", "walk/"],
      ["Access key ID", "test-id"],
      ["Secret access key", "test-secret"],
    ]) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    fireEvent.click(screen.getByRole("button", { name: "Create schedule" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [url, body] = post.mock.calls[0];
    expect(url).toBe("/tracer/export-schedules/");
    expect(body.destination.prefix).toBe("walk/");
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Export schedule created",
        expect.objectContaining({ variant: "success" }),
      ),
    );
  });
});
