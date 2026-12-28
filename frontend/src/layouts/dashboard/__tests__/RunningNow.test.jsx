import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderWithRouter } from "src/utils/test-utils";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn() },
}));

const { default: axios } = await import("src/utils/axios");
const { default: RunningNow } = await import("../RunningNow");

const item = (kind, spec) => ({
  kind,
  state: "running",
  environment_id: "env-1",
  environment_name: "Store support",
  run_test_id: null,
  started_at: "2026-12-01T00:00:00Z",
  ...spec,
});
const ITEMS = [
  item("run", { id: "run-1", name: "Run 12", run_test_id: "test-1" }),
  item("fix", { id: "fix-1", name: "Epoch 4" }),
  item("build", { id: "env-2", environment_id: "env-2", name: "Parcel desk" }),
  item("build", {
    id: "env-3",
    environment_id: "env-3",
    name: "Hotel desk",
    state: "waiting",
  }),
];

let allowed;
let items;
beforeEach(() => {
  allowed = true;
  items = ITEMS;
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
    <QueryClientProvider client={new QueryClient()}>
      <RunningNow {...props} />
    </QueryClientProvider>,
  );

describe("RunningNow", () => {
  it("counts what runs apart from what waits, and links each one", async () => {
    show();
    await userEvent.click(
      await screen.findByRole("button", { name: "3 running · 1 waiting" }),
    );
    const list = screen.getByRole("dialog", { name: "Running now" });
    const links = within(list)
      .getAllByRole("link")
      .map((one) => one.getAttribute("href"));
    expect(links).toEqual([
      "/dashboard/simulate/environments/env-3",
      "/dashboard/simulate/environments/env-1/runs/test-1/run-1",
      "/dashboard/simulate/environments/env-1/improvements/fix-1",
      "/dashboard/simulate/environments/env-2",
    ]);
    expect(list).toHaveTextContent("Needs your answer");
    await userEvent.click(within(list).getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("shows only the count in the narrow menu", async () => {
    show({ collapsed: true });
    expect(
      await screen.findByRole("button", { name: "3 running · 1 waiting" }),
    ).toHaveTextContent(/^3$/);
  });

  it("shows nothing when nothing is active", async () => {
    items = [];
    show();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("asks nothing where the deployment can't count active work", async () => {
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
