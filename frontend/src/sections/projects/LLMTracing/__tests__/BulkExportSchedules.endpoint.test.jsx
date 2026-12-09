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
  default: { get, patch, post: vi.fn(), delete: vi.fn() },
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));

afterEach(() => {
  cleanup();
  get.mockReset();
  patch.mockReset();
});

const schedule = (endpointUrl) => ({
  id: "sched-1",
  project_id: "project",
  row_type: "traces",
  filters: { filters: [] },
  format: "csv",
  fields: [],
  compression: "none",
  destination: {
    bucket: "walk-bucket",
    prefix: "walk/",
    region: "us-east-1",
    endpoint_url: endpointUrl,
  },
  interval: "daily",
  last_run_at: null,
  enabled: true,
  created_at: "2026-11-01T00:00:00Z",
  updated_at: "2026-11-01T00:00:00Z",
});

async function changeRegion(item, region) {
  get.mockResolvedValueOnce({ data: { results: [item] } });
  render(
    <BulkExportButton projectId="project" rowType="traces" filters={[]} />,
  );
  fireEvent.click(screen.getByRole("button", { name: "Manage schedules" }));
  const dialog = await screen.findByRole("dialog", {
    name: "Export schedules",
  });
  await within(dialog).findByText(/walk-bucket/);
  fireEvent.click(within(dialog).getByRole("button", { name: /edit/i }));
  fireEvent.change(await screen.findByLabelText("Region"), {
    target: { value: region },
  });
  patch.mockResolvedValueOnce({ data: item });
  fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(patch).toHaveBeenCalledTimes(1));
  return patch.mock.calls[0][1].destination;
}

describe("editing a schedule's region", () => {
  it("drops the old region's AWS endpoint instead of re-sending it", async () => {
    const destination = await changeRegion(
      schedule("https://s3.us-east-1.amazonaws.com"),
      "eu-west-1",
    );
    expect(destination).toEqual({
      bucket: "walk-bucket",
      prefix: "walk/",
      region: "eu-west-1",
    });
  });

  it("keeps an operator endpoint that does not depend on the region", async () => {
    const destination = await changeRegion(
      schedule("https://storage.example.test"),
      "eu-west-1",
    );
    expect(destination).toEqual({
      bucket: "walk-bucket",
      prefix: "walk/",
      region: "eu-west-1",
      endpoint_url: "https://storage.example.test",
    });
  });
});
