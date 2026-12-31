import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const { enqueueSnackbar } = await import("notistack");
const { default: axios } = await import("src/utils/axios");
const { default: Activity } = await import("../Activity");

const item = (kind, spec) => ({
  kind,
  state: "running",
  environment_id: "env-1",
  environment_name: "Store support",
  run_test_id: null,
  started_at: "2026-12-01T00:00:00Z",
  finished_at: null,
  done: null,
  total: null,
  pass_rate: null,
  ...spec,
});
const RUNNING = [
  item("run", {
    id: "run-12",
    name: "Run 12",
    run_test_id: "test-1",
    done: 17,
    total: 40,
  }),
  item("fix", { id: "fix-1", name: "Epoch 4" }),
];
const WAITING = item("build", {
  id: "env-3",
  environment_id: "env-3",
  name: "Hotel desk",
  state: "waiting",
});
const BROKE = item("run", {
  id: "run-11",
  name: "Run 11",
  run_test_id: "test-1",
  state: "failed",
  finished_at: "2026-12-01T01:00:00Z",
});
const PASSED = item("run", {
  id: "run-10",
  name: "Run 10",
  run_test_id: "test-1",
  state: "finished",
  finished_at: "2026-11-30T01:00:00Z",
  pass_rate: 85.4,
});

let allowed;
let items;
let client;
beforeEach(() => {
  localStorage.clear();
  enqueueSnackbar.mockReset();
  allowed = true;
  items = [...RUNNING, WAITING, BROKE, PASSED];
  client = new QueryClient();
  axios.get.mockReset().mockImplementation(async (url) =>
    url === "/simulate/api/active-work/"
      ? { data: { items } }
      : {
          data: {
            features: allowed
              ? { "simulate.activeWork": { allowed: true } }
              : {},
          },
        },
  );
});
const show = (props) =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <Activity {...props} />
    </QueryClientProvider>,
  );
const icon = (name) => screen.findByRole("button", { name });
const refresh = () =>
  act(() => client.refetchQueries({ queryKey: ["simulate-active-work"] }));

describe("Activity", () => {
  it("groups the work by what it asks of the reader, and links each one", async () => {
    show();
    await userEvent.click(
      await icon("Activity: 1 needs you, 1 didn't finish, 2 running"),
    );
    const panel = screen.getByRole("dialog", { name: "Activity" });
    const group = (name) => within(within(panel).getByRole("list", { name }));
    expect(
      group("Needs you").getByRole("link", { name: "Answer" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments/env-3");
    const hrefs = (name) =>
      group(name)
        .getAllByRole("link")
        .map((one) => one.getAttribute("href"));
    expect(hrefs("Running")).toEqual([
      "/dashboard/simulate/environments/env-1/runs/test-1/run-12",
      "/dashboard/simulate/environments/env-1/improvements/fix-1",
    ]);
    expect(group("Running").getByText(/17 of 40 scenarios/)).toBeVisible();
    expect(group("Finished").getByText(/didn't finish/)).toBeVisible();
    expect(group("Finished").getByText(/85% passed/)).toBeVisible();
    await userEvent.click(within(panel).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    // Closed, the icon is still there to open it again.
    expect(await icon(/^Activity/)).toBeVisible();
  });

  it("marks broken work until the panel is opened, also after a reload", async () => {
    items = [BROKE, PASSED];
    const { unmount } = show();
    await userEvent.click(await icon("Activity: 1 didn't finish"));
    expect(screen.queryByTestId("activity-failed")).toBeNull();
    unmount();
    show();
    await screen.findByRole("button", { name: "Activity" });
    await refresh();
    expect(screen.queryByTestId("activity-failed")).toBeNull();
    items = [{ ...BROKE, id: "run-13", finished_at: "2026-12-02T00:00:00Z" }];
    await refresh();
    expect(await screen.findByTestId("activity-failed")).toBeInTheDocument();
  });

  it("stays, and says so, when there is no work", async () => {
    items = [];
    show();
    await userEvent.click(await icon("Activity"));
    expect(await screen.findByText("Nothing yet")).toBeVisible();
  });

  it("alerts once when work stops for an answer, not for what already waited", async () => {
    items = [WAITING];
    show();
    await icon("Activity: 1 needs you");
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    items = [WAITING, { ...WAITING, id: "env-4", name: "Clinic line" }];
    await refresh();
    await icon("Activity: 2 need you");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    items = [...items, RUNNING[0]];
    await refresh();
    await icon("Activity: 2 need you, 1 running");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar.mock.calls[0][0]).toBe(
      "Clinic line needs your answer",
    );
  });

  it("shows nothing, and asks nothing, where the deployment can't list it", async () => {
    allowed = false;
    show();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button")).toBeNull();
  });
});
